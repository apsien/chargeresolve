"""The store's MCP server: its tools, the store each token is for, the agent's views and
their ids, and refusals with the store's codes."""

import json
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import Engine, create_engine

from chargeresolve_adapters.mcp import differences, load_pins
from chargeresolve_store.generator import Dataset, generate
from chargeresolve_store.main import create_app
from chargeresolve_store.seed import load
from chargeresolve_store.settings import Settings

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
TOKENS = {"outdoor": "outdoor-token", "home": "home-token"}
PINS = Path(__file__).parents[3] / "config" / "mcp" / "store.json"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def outdoor() -> Dataset:
    return generate("outdoor", seed=3, now=NOW, customers=40, orders=150)


@pytest.fixture(scope="module")
def engine(make_database: Callable[[str], str], outdoor: Dataset) -> Engine:
    engine = create_engine(make_database("larkfield_mcp_test"))
    load(engine, [outdoor])
    return engine


@pytest.fixture
async def app(engine: Engine) -> AsyncIterator[FastAPI]:
    app = create_app(Settings(mcp_tokens=TOKENS), engine)
    async with app.router.lifespan_context(app):
        yield app


def _http(app: FastAPI, token: str | None) -> httpx2.AsyncClient:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    transport = httpx2.ASGITransport(app=app)
    return httpx2.AsyncClient(transport=transport, base_url="http://larkfield", headers=headers)


async def _call(app: FastAPI, name: str, arguments: dict[str, Any], token: str) -> Any:
    async with (
        _http(app, token) as http,
        Client(streamable_http_client("/mcp/", http_client=http)) as client,
    ):
        return await client.call_tool(name, arguments)


def _error(result: Any) -> dict[str, str]:
    assert result.is_error
    text = result.content[0].text
    error: dict[str, str] = json.loads(text[text.index("{") :])
    return error


@pytest.mark.anyio
async def test_the_tools_are_as_reviewed(app: FastAPI) -> None:
    """Changing a tool means reviewing the change: make mcp-pin."""
    async with (
        _http(app, TOKENS["home"]) as http,
        Client(streamable_http_client("/mcp/", http_client=http)) as client,
    ):
        listed = (await client.list_tools()).tools

    assert differences(load_pins(PINS), listed) == {}
    hints = {tool.name: tool.annotations.read_only_hint for tool in listed if tool.annotations}
    assert hints == {
        "get_order": True,
        "get_shipment_tracking": True,
        "list_recent_orders": True,
        "get_product": True,
        "get_policy": True,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("token", [None, "not-a-store's-token"])
async def test_a_stores_token_is_needed(app: FastAPI, token: str | None) -> None:
    async with _http(app, token) as http:
        response = await http.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})

    assert response.status_code == 401


@pytest.mark.anyio
async def test_an_order_for_the_agent_has_no_contact_details(
    app: FastAPI, outdoor: Dataset
) -> None:
    order_id = outdoor.scenarios["partial_shipment"][0]

    result = await _call(app, "get_order", {"order_id": order_id}, TOKENS["outdoor"])

    view = result.structured_content
    assert view["order_id"] == order_id and view["status"] == "partially_shipped"
    assert view["items_not_yet_shipped"]
    text = json.dumps(view)
    order = next(o for o in outdoor.orders if o["id"] == order_id)
    customer = next(c for c in outdoor.customers if c["id"] == order["customer_id"])
    for detail in (customer["email"], customer["phone"], order["shipping_address"]["line1"]):
        assert detail not in text
    assert view["ships_to"].endswith(order["shipping_address"]["region"])


@pytest.mark.anyio
async def test_a_token_reads_only_its_own_stores_orders(app: FastAPI, outdoor: Dataset) -> None:
    order_id = outdoor.orders[0]["id"]

    result = await _call(app, "get_order", {"order_id": order_id}, TOKENS["home"])

    assert _error(result)["code"] == "order_not_found"


@pytest.mark.anyio
async def test_tracking_events_and_refunds_have_ids_to_cite(app: FastAPI, outdoor: Dataset) -> None:
    refund = outdoor.refunds[0]
    fulfillment = next(f for f in outdoor.fulfillments if f["order_id"] == refund["order_id"])
    last = [e for e in outdoor.tracking_events if e["fulfillment_id"] == fulfillment["id"]][-1]
    arguments = {"order_id": refund["order_id"]}

    tracking = await _call(app, "get_shipment_tracking", arguments, TOKENS["outdoor"])
    order = await _call(app, "get_order", arguments, TOKENS["outdoor"])

    shipment = tracking.structured_content["shipments"][0]
    assert shipment["shipment_id"] == fulfillment["id"]
    assert shipment["recent_events"][-1]["event_id"] == f"{fulfillment['id']}:{last['seq']}"
    assert order.structured_content["refunds"][0]["refund_id"] == refund["id"]
    placed = next(o for o in outdoor.orders if o["id"] == refund["order_id"])
    assert order.structured_content["customer_id"] == placed["customer_id"]


@pytest.mark.anyio
async def test_the_stores_faults_reach_the_tools(engine: Engine, outdoor: Dataset) -> None:
    app = create_app(Settings(mcp_tokens=TOKENS, fault_error_rate=1.0), engine)
    async with app.router.lifespan_context(app):
        result = await _call(
            app, "get_order", {"order_id": outdoor.orders[0]["id"]}, TOKENS["outdoor"]
        )

    assert _error(result)["code"] == "unavailable"


@pytest.mark.anyio
async def test_an_order_shows_its_tracking_numbers_and_accepted_policies(
    app: FastAPI, outdoor: Dataset
) -> None:
    shipped = outdoor.fulfillments[0]

    result = await _call(app, "get_order", {"order_id": shipped["order_id"]}, TOKENS["outdoor"])

    view = result.structured_content
    assert view["shipments"][0]["tracking_number"] == shipped["tracking_number"]
    assert view["shipments"][0]["shipment_id"] == shipped["id"]
    assert [p["policy_id"] for p in view["accepted_policies"]] == ["refunds", "returns", "shipping"]


@pytest.mark.anyio
async def test_a_product_and_a_policy_are_shown_as_the_customer_saw_them(
    app: FastAPI, outdoor: Dataset
) -> None:
    sku = outdoor.products[0]["sku"]

    product = await _call(app, "get_product", {"sku": sku}, TOKENS["outdoor"])
    policy = await _call(app, "get_policy", {"name": "returns"}, TOKENS["outdoor"])
    missing = await _call(app, "get_policy", {"name": "warranty"}, TOKENS["outdoor"])

    assert product.structured_content["description"] == outdoor.products[0]["description"]
    assert policy.structured_content["policy_id"] == "returns"
    assert "30 days" in policy.structured_content["text"]
    assert _error(missing)["code"] == "not_found"
