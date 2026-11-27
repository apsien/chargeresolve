"""The carrier: its data built from the store's shipments, with a proof of delivery for
signed and some other deliveries; its tools as reviewed; a token needed."""

import random
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import create_engine

from chargeresolve_adapters.mcp import differences, load_pins
from chargeresolve_carrier.main import create_app
from chargeresolve_carrier.seed import CarrierData, build, load
from chargeresolve_carrier.settings import Settings
from chargeresolve_store.generator import Dataset, generate

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
TOKENS = {"larkfield-outdoor": "carrier-token"}
PINS = Path(__file__).parents[3] / "config" / "mcp" / "carrier.json"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def data() -> Dataset:
    return generate("outdoor", seed=3, now=NOW, customers=40, orders=150)


@pytest.fixture(scope="module")
def signed_shipment(data: Dataset) -> str:
    return next(f["id"] for f in data.fulfillments if f["status"] == "delivered")


@pytest.fixture(scope="module")
def carrier(data: Dataset, signed_shipment: str) -> CarrierData:
    return build(data, {signed_shipment: "J. Rivera"}, random.Random(3))


@pytest.fixture
async def app(make_database: Callable[[str], str], carrier: CarrierData) -> AsyncIterator[FastAPI]:
    engine = create_engine(make_database("carrier_test"))
    load(engine, carrier)
    app = create_app(Settings(mcp_tokens=TOKENS), engine)
    async with app.router.lifespan_context(app):
        yield app


async def _call(app: FastAPI, name: str, arguments: dict[str, Any], token: str) -> Any:
    transport = httpx2.ASGITransport(app=app)
    headers = {"Authorization": f"Bearer {token}"}
    async with (
        httpx2.AsyncClient(transport=transport, base_url="http://c", headers=headers) as http,
        Client(streamable_http_client("/mcp/", http_client=http)) as client,
    ):
        return await client.call_tool(name, arguments)


def test_every_shipment_and_event_comes_from_the_store(data: Dataset, carrier: CarrierData) -> None:
    assert len(carrier.shipments) == len(data.fulfillments)
    assert len(carrier.tracking_events) == len(data.tracking_events)
    assert {e["event_id"] for e in carrier.tracking_events} == {
        f"{e['fulfillment_id']}:{e['seq']}" for e in data.tracking_events
    }


def test_proofs_are_only_for_deliveries_and_the_signed_one_has_its_signer(
    data: Dataset, carrier: CarrierData, signed_shipment: str
) -> None:
    delivered = {f["tracking_number"] for f in data.fulfillments if f["status"] == "delivered"}
    number = next(f["tracking_number"] for f in data.fulfillments if f["id"] == signed_shipment)
    proofs = {p["tracking_number"]: p for p in carrier.proofs_of_delivery}

    assert set(proofs) <= delivered
    assert proofs[number]["signed_by"] == "J. Rivera"
    assert proofs[number]["signature_url"]
    assert any(p["signed_by"] is None for p in proofs.values())  # left at the door


@pytest.mark.anyio
async def test_tracking_and_proof_cite_the_stores_ids(
    app: FastAPI, data: Dataset, signed_shipment: str
) -> None:
    number = next(f["tracking_number"] for f in data.fulfillments if f["id"] == signed_shipment)

    tracking = await _call(app, "get_tracking", {"tracking_number": number}, "carrier-token")
    proof = await _call(app, "get_proof_of_delivery", {"tracking_number": number}, "carrier-token")
    missing = await _call(app, "get_tracking", {"tracking_number": "nope"}, "carrier-token")

    events = tracking.structured_content["events"]
    assert events[-1]["event_id"] == f"{signed_shipment}:{len(events)}"
    assert events[-1]["status"] == "delivered"
    assert (proof.structured_content["pod_id"], proof.structured_content["signed_by"]) == (
        signed_shipment,
        "J. Rivera",
    )
    assert missing.is_error


@pytest.mark.anyio
async def test_the_tools_are_as_reviewed_and_need_a_token(app: FastAPI) -> None:
    """Changing a tool means reviewing the change: make mcp-pin."""
    transport = httpx2.ASGITransport(app=app)
    headers = {"Authorization": "Bearer carrier-token"}
    async with (
        httpx2.AsyncClient(transport=transport, base_url="http://c", headers=headers) as http,
        Client(streamable_http_client("/mcp/", http_client=http)) as client,
    ):
        listed = (await client.list_tools()).tools
    async with httpx2.AsyncClient(transport=transport, base_url="http://c") as anonymous:
        refused = await anonymous.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})

    assert differences(load_pins(PINS), listed) == {}
    assert refused.status_code == 401
