"""GatewayChatModel against the gateway (in process, with scripted Messages API responses):
the conversion both ways, tools, structured output, errors, and where its generations sit
in the trace."""

from typing import Any

import httpx2
import pytest
from gateway_fakes import make_harness, overloaded
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import BaseModel

import chargeresolve_telemetry as telemetry
from chargeresolve_agents.chat_model import DISPUTE, NAMES, GatewayChatModel, _gateway_error
from chargeresolve_domain.errors import ModelRefused, ModelUnavailable
from chargeresolve_gateway.main import create_app
from chargeresolve_gateway.settings import Settings

pytestmark = pytest.mark.anyio
TENANT = "larkfield-outdoor"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _message(*blocks: dict[str, Any], stop_reason: str = "end_turn") -> dict[str, Any]:
    return {
        "type": "message",
        "role": "assistant",
        "content": list(blocks),
        "stop_reason": stop_reason,
        "usage": {"input_tokens": 120, "output_tokens": 30},
    }


def _text(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _tool_use(id_: str, name: str, **arguments: Any) -> dict[str, Any]:
    return {"type": "tool_use", "id": id_, "name": name, "input": arguments}


THINKING = {"type": "thinking", "thinking": "", "signature": "sig-abc"}


class Gateway:
    """An in-process gateway with scripted responses for its one route's model."""

    def __init__(self, script: list[Any], **route: Any):
        self.harness = make_harness({"model-a": script, "model-b": []}, **route)
        settings = Settings(_env_file=None, gateway_api_key=None)  # type: ignore[call-arg]
        self.app = create_app(settings, executor=self.harness.executor)

    async def __aenter__(self) -> "Gateway":
        self._lifespan = self.app.router.lifespan_context(self.app)
        await self._lifespan.__aenter__()
        self.http = httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=self.app),
            base_url="http://gateway",
            event_hooks=telemetry.HTTP_HOOKS,
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.http.aclose()
        await self._lifespan.__aexit__(None, None, None)

    def model(self, tenant: str = TENANT) -> GatewayChatModel:
        return GatewayChatModel(http=self.http, route="test", tenant_id=tenant)

    @property
    def requests(self) -> list[dict[str, Any]]:
        return [params for _, params in self.harness.platform.calls]


@tool
def get_order(order_id: str) -> str:
    """An order's status and shipments."""
    return order_id


async def test_a_conversation_with_tool_calls_goes_out_as_the_messages_api() -> None:
    async with Gateway([_message(_text("Done."))]) as gateway:
        await gateway.model().ainvoke(
            [
                SystemMessage("You gather evidence."),
                HumanMessage("Dispute dp_0001"),
                AIMessage(
                    "Looking both up.",
                    tool_calls=[
                        {"name": "get_order", "args": {"order_id": "LO-1"}, "id": "t1"},
                        {"name": "get_order", "args": {"order_id": "LO-2"}, "id": "t2"},
                    ],
                ),
                ToolMessage('{"order_id": "LO-1"}', tool_call_id="t1"),
                ToolMessage("not_found: no order LO-2", tool_call_id="t2", status="error"),
            ]
        )

    sent = gateway.requests[0]
    assert sent["system"] == "You gather evidence."
    assert [turn["role"] for turn in sent["messages"]] == ["user", "assistant", "user"]
    assert sent["messages"][1]["content"] == [
        _text("Looking both up."),
        _tool_use("t1", "get_order", order_id="LO-1"),
        _tool_use("t2", "get_order", order_id="LO-2"),
    ]
    assert sent["messages"][2]["content"] == [
        {"type": "tool_result", "tool_use_id": "t1", "content": '{"order_id": "LO-1"}'},
        {
            "type": "tool_result",
            "tool_use_id": "t2",
            "content": "not_found: no order LO-2",
            "is_error": True,
        },
    ]


async def test_tool_calls_come_back_and_the_blocks_are_replayed_unchanged() -> None:
    answer = _message(
        THINKING,
        _tool_use("t1", "get_order", order_id="LO-1"),
        _tool_use("t2", "get_order", order_id="LO-2"),
        stop_reason="tool_use",
    )
    async with Gateway([answer, _message(_text("Done."))]) as gateway:
        model = gateway.model().bind_tools([get_order], tool_choice="auto")
        first = await model.ainvoke([HumanMessage("Orders LO-1 and LO-2")])
        assert isinstance(first, AIMessage)
        await model.ainvoke(
            [
                HumanMessage("Orders LO-1 and LO-2"),
                first,
                ToolMessage("{}", tool_call_id="t1"),
                ToolMessage("{}", tool_call_id="t2"),
            ]
        )

    assert [(c["name"], c["args"], c["id"]) for c in first.tool_calls] == [
        ("get_order", {"order_id": "LO-1"}, "t1"),
        ("get_order", {"order_id": "LO-2"}, "t2"),
    ]
    assert first.usage_metadata == {"input_tokens": 120, "output_tokens": 30, "total_tokens": 150}
    assert first.response_metadata["stop_reason"] == "tool_use"
    assert first.response_metadata["model_name"] == "model-a"
    tools = gateway.requests[0]["tools"]
    assert tools[0]["name"] == "get_order"
    assert tools[0]["input_schema"]["properties"] == {"order_id": {"type": "string"}}
    assert gateway.requests[0]["tool_choice"] == {"type": "auto"}
    # Thinking blocks go back exactly as they came.
    assert gateway.requests[1]["messages"][1]["content"] == answer["content"]


class Plan(BaseModel):
    agents: list[str]


async def test_structured_output_uses_the_messages_apis_own() -> None:
    async with Gateway([_message(_text('{"agents": ["order", "shipping"]}'))]) as gateway:
        plan = await gateway.model().with_structured_output(Plan).ainvoke("Which agents?")

    assert plan == Plan(agents=["order", "shipping"])
    output_format = gateway.requests[0]["output_config"]["format"]
    assert output_format["type"] == "json_schema"
    assert output_format["schema"]["additionalProperties"] is False
    assert "tool_choice" not in gateway.requests[0]


async def test_an_agents_provider_strategy_becomes_the_output_format() -> None:
    response_format = {
        "type": "json_schema",
        "json_schema": {"name": "Plan", "schema": Plan.model_json_schema()},
    }
    async with Gateway([_message(_text("{}"))]) as gateway:
        await gateway.model().bind_tools([get_order], response_format=response_format).ainvoke("x")

    sent = gateway.requests[0]
    assert sent["output_config"]["format"]["schema"]["properties"] == {
        "agents": {"items": {"type": "string"}, "title": "Agents", "type": "array"}
    }
    assert [t["name"] for t in sent["tools"]] == ["get_order"]


async def test_the_gateways_refusals_are_domain_errors() -> None:
    async with Gateway([]) as gateway:
        with pytest.raises(ModelRefused) as refused:
            await gateway.model(tenant="no-such-merchant").ainvoke("Hi")

    assert refused.value.kind == "unknown_tenant"


async def test_every_model_failing_is_unavailable() -> None:
    async with Gateway([overloaded()] * 2, fallbacks=[]) as gateway:
        with pytest.raises(ModelUnavailable):
            await gateway.model().ainvoke("Hi")


async def test_a_generation_sits_under_the_agent_that_made_it(
    spans: InMemorySpanExporter,
) -> None:
    """Langfuse gets only the spans marked as observations (the collector's filter), so the
    gateway's llm.call must be the agent span's child, not the child of the HTTP server
    span in between, which is dropped."""
    async with Gateway([_message(_text("Done."))]) as gateway:
        attributes = {"langfuse.observation.type": "agent"}
        with telemetry.TRACER.start_as_current_span("order", attributes=attributes):
            await gateway.model().ainvoke("Hi")

    ended = {span.context.span_id: span for span in spans.get_finished_spans()}
    call = next(span for span in ended.values() if span.name == "llm.call")
    agent = next(span for span in ended.values() if span.name == "order")

    # Langfuse never sees the dropped spans, so the parent itself must be a kept one.
    assert call.parent is not None
    assert call.parent.span_id == agent.context.span_id
    assert call.context.trace_id == agent.context.trace_id
    # No client span on the agent's side: the agent's only children are the gateway's.
    clients = [s for s in ended.values() if s.kind.name == "CLIENT"]
    assert clients == []


async def test_a_call_made_for_a_dispute_names_it_for_the_dispute_budget() -> None:
    async with Gateway([_message(_text("One.")), _message(_text("Two."))]) as gateway:
        token = DISPUTE.set("dp_0003")
        try:
            await gateway.model().ainvoke([HumanMessage("For the dispute")])
        finally:
            DISPUTE.reset(token)
        await gateway.model().ainvoke([HumanMessage("For no dispute")])

    assert [r.context.dispute_id for r in gateway.harness.metered] == ["dp_0003", None]


async def test_a_call_sends_the_rounds_known_names_for_langfuse() -> None:
    async with Gateway([_message(_text("One.")), _message(_text("Two."))]) as gateway:
        token = NAMES.set({"J. Rivera"})
        try:
            await gateway.model().ainvoke([HumanMessage("Signed for by J. Rivera")])
        finally:
            NAMES.reset(token)
        await gateway.model().ainvoke([HumanMessage("No names known")])

    assert [r.context.mask for r in gateway.harness.metered] == [("J. Rivera",), ()]


def test_a_refusal_for_a_limit_carries_the_limit() -> None:
    body = {"error": {"type": "budget_exceeded", "message": "used up", "limit": "monthly"}}
    budget = _gateway_error(httpx2.Response(429, json=body))
    other = _gateway_error(
        httpx2.Response(403, json={"error": {"type": "unknown_tenant", "message": "?"}})
    )

    assert isinstance(budget, ModelRefused) and (budget.kind, budget.limit) == (
        "budget_exceeded",
        "monthly",
    )
    assert isinstance(other, ModelRefused) and other.limit is None
