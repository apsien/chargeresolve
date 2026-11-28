"""The gateway's metrics and its llm.call spans' payloads for Langfuse, read
in memory."""

import gc
import json
import uuid
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from gateway_fakes import make_harness, message, overloaded, stream_events
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from chargeresolve_gateway.executor import CallContext, GatewayError, _masked_json
from chargeresolve_gateway.main import create_app
from chargeresolve_gateway.metering import to_row
from chargeresolve_gateway.settings import Settings
from chargeresolve_pii.personal import mask
from chargeresolve_pii.prohibited import redact

pytestmark = pytest.mark.anyio

Points = Callable[[str], list[tuple[dict[str, Any], float]]]
CONVERSATION = uuid.uuid4()
CONTEXT = CallContext(tenant_id="larkfield-outdoor", conversation_id=CONVERSATION)
CUSTOMER = (
    "I'm jo.park@example.com, call me on (415) 555-0132. My card is 4111 1111 1111 1111. "
    "Where are my boots?"
)
REQUEST = {"system": "You help.", "messages": [{"role": "user", "content": CUSTOMER}]}


async def test_a_call_is_counted(metrics: Points) -> None:
    harness = make_harness(
        {"model-a": [overloaded(), overloaded()], "model-b": [message(output_tokens=40)]}
    )

    await harness.executor.generate("test", REQUEST, CONTEXT)

    labels = {"tenant": "larkfield-outdoor", "route": "test", "model": "model-b"}
    assert metrics("llm.calls") == [
        ({**labels, "platform": "anthropic", "outcome": "ok", "fallback_used": True}, 1)
    ]
    assert sorted((a["kind"], v) for a, v in metrics("llm.tokens")) == [
        ("input", 100),
        ("output", 40),
    ]
    assert metrics("llm.cost_usd") == [(labels, pytest.approx(0.00018))]
    assert metrics("llm.duration") == [({**labels, "outcome": "ok"}, 1)]
    assert metrics("llm.ttft") == []  # not streamed


async def test_a_stream_records_its_time_to_first_token(metrics: Points) -> None:
    harness = make_harness({"model-a": [stream_events("Hi")]})

    [item async for item in harness.executor.stream("test", REQUEST, CONTEXT)]

    (attributes, count), *_ = metrics("llm.ttft")
    assert attributes["model"] == "model-a" and count == 1


async def test_an_open_circuit_is_reported(metrics: Points) -> None:
    harness = make_harness(
        {"model-a": [overloaded()] * 5, "model-b": [overloaded()] * 5}, max_attempts=5
    )

    with pytest.raises(GatewayError):
        await harness.executor.generate("test", REQUEST, CONTEXT)

    gc.collect()  # other tests' breakers, for the same models, report only while they exist
    states = metrics("llm.circuit_state")
    for model in ("model-a", "model-b"):
        assert ({"platform": "anthropic", "model": model}, 2) in states  # open
    (attributes, _), *_ = metrics("llm.calls")
    assert attributes["outcome"] == "unavailable"


async def test_the_span_has_the_masked_prompt_and_completion(spans: InMemorySpanExporter) -> None:
    harness = make_harness(
        {"model-a": [message("Your boots ship today, Jo (jo.park@example.com).")]}
    )

    await harness.executor.generate("test", REQUEST, CONTEXT)

    (call,) = [s for s in spans.get_finished_spans() if s.name == "llm.call"]
    attributes = dict(call.attributes or {})
    prompt = str(attributes["langfuse.observation.input"])
    assert "Where are my boots?" in prompt and "You help." in prompt
    assert "[EMAIL]" in prompt and "[PHONE]" in prompt and "[REDACTED_CARD]" in prompt
    for value in ("jo.park@example.com", "555-0132", "4111"):
        assert value not in prompt
    completion = str(attributes["langfuse.observation.output"])
    assert "Your boots ship today, Jo ([EMAIL])." in completion
    assert attributes["langfuse.observation.type"] == "generation"
    assert attributes["langfuse.observation.model.name"] == "model-a"
    assert attributes["langfuse.session.id"] == str(CONVERSATION)
    assert attributes["langfuse.trace.metadata.tenant"] == "larkfield-outdoor"
    assert json.loads(str(attributes["langfuse.observation.usage_details"]))["input"] == 100
    assert json.loads(str(attributes["langfuse.observation.cost_details"])) == {"total": 0.00014}


def test_the_callers_names_are_masked_for_langfuse_only(spans: InMemorySpanExporter) -> None:
    """Over HTTP: the request's `mask` names reach the span masked, and the model as sent."""
    harness = make_harness({"model-a": [message("Signed for by J. Rivera, so Jane got it.")]})
    body = {
        "route": "test",
        "tenant_id": "larkfield-outdoor",
        "request": {"messages": [{"role": "user", "content": "signed_by: J. Rivera"}]},
        "mask": ["J. Rivera", "Jane Rivera"],
    }
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    with TestClient(create_app(settings, executor=harness.executor)) as client:
        assert client.post("/v1/generate", json=body).status_code == 200

    (call,) = [s for s in spans.get_finished_spans() if s.name == "llm.call"]
    attributes = dict(call.attributes or {})
    assert "signed_by: [NAME]" in str(attributes["langfuse.observation.input"])
    completion = str(attributes["langfuse.observation.output"])
    assert "Signed for by [NAME], so [NAME] got it." in completion
    (_, params) = harness.platform.calls[0]
    assert params["messages"][0]["content"] == "signed_by: J. Rivera"
    row = to_row(harness.metered[0])  # what metering stores: no names
    assert "Rivera" not in str({c.key: getattr(row, c.key) for c in row.__table__.columns})


async def test_a_streamed_completion_is_put_together(spans: InMemorySpanExporter) -> None:
    events = stream_events("Your boots")
    events.insert(
        4,
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": "t1", "name": "get_order", "input": {}},
        },
    )
    events.insert(
        5,
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"order_id": "LO-1"}'},
        },
    )
    harness = make_harness({"model-a": [events]})

    [item async for item in harness.executor.stream("test", REQUEST, CONTEXT)]

    (call,) = [s for s in spans.get_finished_spans() if s.name == "llm.call"]
    attributes = dict(call.attributes or {})
    assert json.loads(str(attributes["langfuse.observation.output"])) == [
        {"type": "text", "text": "Your boots"},
        {"type": "tool_use", "name": "get_order", "input": '{"order_id": "LO-1"}'},
    ]
    assert "langfuse.observation.completion_start_time" in attributes


async def test_embeddings_have_no_texts(spans: InMemorySpanExporter) -> None:
    harness = make_harness({})

    await harness.executor.embed("embed", [CUSTOMER], "query", CONTEXT)

    (call,) = [s for s in spans.get_finished_spans() if s.name == "llm.call"]
    attributes = dict(call.attributes or {})
    assert attributes["langfuse.observation.type"] == "embedding"
    assert not {"langfuse.observation.input", "langfuse.observation.output"} & set(attributes)


def test_a_payload_is_masked_as_a_whole_would_be() -> None:
    request = {
        "system": [{"type": "text", "text": "Card on file: 4111 1111 1111 1111"}],
        "tools": [{"name": "get_order", "description": "Call +1 415 555 0100"}],
        "messages": [{"role": "user", "content": "I'm ada.lee@example.com, café"}],
        "max_tokens": 5,
    }

    for _ in range(2):  # the system prompt and tools from the cache the second time
        assert _masked_json(request) == mask(redact(json.dumps(request, ensure_ascii=False)).text)
    assert "4111" not in _masked_json(request) and "ada.lee" not in _masked_json(request)
