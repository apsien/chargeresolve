"""The MCP client against the store's MCP server: calls checked against the reviewed copy
of the server's tools (config/mcp/store.json), before and after each call."""

import copy
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi import FastAPI
from sqlalchemy import Engine, create_engine

from chargeresolve_adapters.mcp import McpTools, ToolRefused, load_pins
from chargeresolve_domain.errors import UpstreamError
from chargeresolve_store.generator import Dataset, generate
from chargeresolve_store.main import create_app
from chargeresolve_store.seed import load
from chargeresolve_store.settings import Settings

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=UTC)
TOKEN = "outdoor-token"
PINS = load_pins(Path(__file__).parents[3] / "config" / "mcp" / "store.json")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def outdoor() -> Dataset:
    return generate("outdoor", seed=7, now=NOW, customers=60, orders=250)


@pytest.fixture(scope="module")
def engine(make_database: Callable[[str], str], outdoor: Dataset) -> Engine:
    engine = create_engine(make_database("chargeresolve_mcp_client_test"))
    load(engine, [outdoor])
    return engine


@pytest.fixture
async def app(engine: Engine) -> AsyncIterator[FastAPI]:
    app = create_app(Settings(mcp_tokens={"outdoor": TOKEN}), engine)
    async with app.router.lifespan_context(app):
        yield app


def _http(app: FastAPI, transport: httpx2.AsyncBaseTransport | None = None) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=transport or httpx2.ASGITransport(app=app),
        base_url="http://store.test",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )


@pytest.fixture
async def tools(app: FastAPI) -> AsyncIterator[McpTools]:
    async with _http(app) as http:
        yield McpTools(http, "/mcp/", PINS, "outdoor")


@pytest.mark.anyio
async def test_a_pinned_tool_returns_its_structured_result(
    tools: McpTools, outdoor: Dataset
) -> None:
    order = outdoor.orders[0]

    view = await tools.call("get_order", {"order_id": order["id"]})

    assert view["order_id"] == order["id"]
    assert view["customer_id"] == order["customer_id"]


def _changed(pins: dict[str, Any], name: str, field: str, value: Any) -> dict[str, Any]:
    changed = copy.deepcopy(pins)
    changed[name][field] = value
    return changed


@pytest.mark.anyio
async def test_a_tool_that_differs_from_its_copy_is_never_called(
    app: FastAPI,
    outdoor: Dataset,
    metrics: Callable[[str], list[tuple[dict[str, Any], float]]],
) -> None:
    order_id = outdoor.orders[0]["id"]
    pins = _changed(PINS, "get_shipment_tracking", "description", "Where an order is.")
    async with _http(app) as http:
        tools = McpTools(http, "/mcp/", pins, "outdoor")

        with pytest.raises(UpstreamError, match="reviewed copy"):
            await tools.call("get_shipment_tracking", {"order_id": order_id})
        view = await tools.call("get_order", {"order_id": order_id})  # the others still work

    assert view["order_id"] == order_id
    assert metrics("mcp.pin_mismatches") == [
        ({"store": "outdoor", "tool": "get_shipment_tracking"}, 1)
    ]


@pytest.mark.anyio
async def test_arguments_are_checked_against_the_copy_before_a_call(tools: McpTools) -> None:
    with pytest.raises(ToolRefused, match="Not arguments of get_order"):
        await tools.call("get_order", {"order_id": "LO-1", "email": "a@example.com"})
    with pytest.raises(ToolRefused, match="don't match"):
        await tools.call("get_order", {"order_id": 101734})
    with pytest.raises(UpstreamError, match="isn't pinned"):
        await tools.call("delete_order", {"order_id": "LO-1"})


@pytest.mark.anyio
async def test_a_result_that_doesnt_match_the_copy_is_not_passed_on(
    app: FastAPI, outdoor: Dataset
) -> None:
    output = copy.deepcopy(PINS["get_order"]["outputSchema"])
    output["required"].append("loyalty_tier")  # the server doesn't send it
    pins = _changed(PINS, "get_order", "outputSchema", output)
    async with _http(app) as http:
        tools = McpTools(http, "/mcp/", pins, "outdoor")
        tools._refused = set()  # as if the copy matched: only the result is checked
        tools._checked_at = float("inf")

        with pytest.raises(UpstreamError, match="unexpected result"):
            await tools.call("get_order", {"order_id": outdoor.orders[0]["id"]})


@pytest.mark.anyio
async def test_a_refusal_keeps_the_stores_code(tools: McpTools) -> None:
    with pytest.raises(ToolRefused) as refused:
        await tools.call("get_order", {"order_id": "LO-999999"})

    assert refused.value.code == "order_not_found"


@pytest.mark.anyio
async def test_a_server_that_cant_be_reached_is_an_upstream_error() -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    async with _http(FastAPI(), httpx2.MockTransport(refuse)) as http:
        tools = McpTools(http, "/mcp/", PINS, "outdoor")

        with pytest.raises(UpstreamError):
            await tools.call("get_order", {"order_id": "LO-1"})
