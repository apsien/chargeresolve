"""The pinned MCP tools as LangChain tools: the reviewed descriptions and schemas, refusals
answered to the model, the citable ids in results, and a real call through the MCP client
to the processor's server."""

import json
import random
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import pytest
from agents_fakes import FakeServer, store
from sqlalchemy import create_engine

from chargeresolve_adapters.mcp import McpTools, ToolRefused, load_pins
from chargeresolve_agents.tools import langchain_tools, sources
from chargeresolve_processor.main import create_app
from chargeresolve_processor.seed import MERCHANT, load, plant
from chargeresolve_processor.settings import Settings
from chargeresolve_store.generator import generate

pytestmark = pytest.mark.anyio
PINS = Path(__file__).parents[3] / "config" / "mcp"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_sources_are_the_citable_ids_in_a_result() -> None:
    result = {
        "order_id": "LO-1",
        "refunds": [{"refund_id": "LO-1-R1"}],
        "returns": [{"return_id": "LO-1-RT1"}],
        "shipments": [{"shipment_id": "LO-1-F1", "recent_events": [{"event_id": "LO-1-F1:6"}]}],
        "other_charges_same_card": [{"charge_id": "ch_LO-0"}],
        "customer_id": "cu_1",
    }

    assert sources(result) == {
        "order:LO-1",
        "refund:LO-1-R1",
        "return:LO-1-RT1",
        "tracking:LO-1-F1:6",
        "charge:ch_LO-0",
    }


async def test_a_tool_is_its_reviewed_copy() -> None:
    server = store()
    (tool,) = langchain_tools(server, ["get_order"])
    pin = load_pins(PINS / "store.json")["get_order"]

    assert (tool.name, tool.description) == ("get_order", pin["description"])
    assert tool.args_schema == pin["inputSchema"]
    result = await tool.ainvoke({"order_id": "LO-100123"})
    assert json.loads(result)["order_id"] == "LO-100123"
    assert server.calls == [("get_order", {"order_id": "LO-100123"})]


async def test_a_refusal_is_the_models_to_read() -> None:
    def refuse(arguments: dict[str, object]) -> dict[str, object]:
        raise ToolRefused("not_found", "No order LO-1")

    (tool,) = langchain_tools(FakeServer("store", {"get_order": refuse}), ["get_order"])

    assert await tool.ainvoke({"order_id": "LO-1"}) == "not_found: No order LO-1"


@pytest.fixture
async def processor_tools(make_database: Callable[[str], str]) -> AsyncIterator[McpTools]:
    now = datetime.now(UTC)
    data = generate("outdoor", seed=42, now=now, customers=500, orders=2000)
    engine = create_engine(make_database("chargeresolve_agents_tools_test"))
    load(engine, plant(data, random.Random(42), now))
    app = create_app(
        Settings(
            mcp_tokens={MERCHANT: "token"},
            issuer_noise=0,
            issuer_delay_s=0,
            second_round_reason_codes=[],
        ),
        engine,
    )
    async with (
        app.router.lifespan_context(app),
        httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app),
            base_url="http://processor",
            headers={"Authorization": "Bearer token"},
        ) as http,
    ):
        yield McpTools(http, "/mcp/", load_pins(PINS / "processor.json"), "processor")
    engine.dispose()


async def test_a_call_goes_through_the_mcp_client(processor_tools: McpTools) -> None:
    (tool,) = langchain_tools(processor_tools, ["get_dispute"])

    dispute = json.loads(await tool.ainvoke({"dispute_id": "dp_0001"}))

    assert dispute["dispute_id"] == "dp_0001"
    assert f"charge:{dispute['charge_id']}" in sources(dispute)
