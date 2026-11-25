from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine

from chargeresolve_store.generator import Dataset, generate
from chargeresolve_store.main import create_app
from chargeresolve_store.seed import load
from chargeresolve_store.settings import Settings

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def datasets() -> dict[str, Dataset]:
    return {"outdoor": generate("outdoor", seed=1, now=NOW, customers=60, orders=250)}


@pytest.fixture(scope="module")
def engine(make_database: Callable[[str], str], datasets: dict[str, Dataset]) -> Engine:
    engine = create_engine(make_database("chargeresolve_store_test"))
    load(engine, list(datasets.values()))
    return engine


@pytest.fixture
def client(engine: Engine) -> TestClient:
    return TestClient(create_app(Settings(), engine))


def test_get_order(client: TestClient, datasets: dict[str, Dataset]) -> None:
    order_id = datasets["outdoor"].scenarios["partial_shipment"][0]

    response = client.get(f"/stores/outdoor/orders/{order_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == order_id
    assert body["status"] == "partially_shipped"
    assert len(body["line_items"]) >= 2
    assert body["fulfillments"][0]["tracking_events"]


def test_orders_are_scoped_to_their_store(client: TestClient, datasets: dict[str, Dataset]) -> None:
    order_id = datasets["outdoor"].orders[0]["id"]

    assert client.get(f"/stores/elsewhere/orders/{order_id}").status_code == 404
    assert client.get("/stores/outdoor/orders/LO-999999").status_code == 404


def test_search_customer_by_email_ignores_case(
    client: TestClient, datasets: dict[str, Dataset]
) -> None:
    customer = datasets["outdoor"].customers[3]

    response = client.get("/stores/outdoor/customers", params={"email": customer["email"].upper()})

    assert [c["id"] for c in response.json()["customers"]] == [customer["id"]]


def test_list_customer_orders_newest_first(
    client: TestClient, datasets: dict[str, Dataset]
) -> None:
    customer_id = datasets["outdoor"].scenarios["frequent_refunder"][0]

    response = client.get(f"/stores/outdoor/customers/{customer_id}/orders", params={"limit": 2})

    orders = response.json()["orders"]
    assert len(orders) == 2
    assert orders[0]["placed_at"] >= orders[1]["placed_at"]


def test_get_product(client: TestClient, datasets: dict[str, Dataset]) -> None:
    product = datasets["outdoor"].products[0]

    body = client.get(f"/stores/outdoor/products/{product['sku']}").json()

    assert body["price_cents"] == product["price_cents"]


def test_injected_faults(engine: Engine) -> None:
    client = TestClient(create_app(Settings(fault_error_rate=1.0), engine))

    assert client.get("/stores/outdoor/orders/LO-100001").status_code == 503
    assert client.get("/healthz").status_code == 200
