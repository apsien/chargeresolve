"""The simulated platforms for load tests: answers in the platforms' shapes, the tool steps
they ask for, and zero usage."""

import json
import math
from typing import Any

import pytest

from chargeresolve_gateway.platforms import simulated
from chargeresolve_gateway.platforms.simulated import SimulatedPlatform, SimulatedRetrievalPlatform

pytestmark = pytest.mark.anyio

TOOLS = [{"name": name} for name in ("get_order", "search_knowledge_base", "verify_order")]


@pytest.fixture(autouse=True)
def _no_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("CREATE_SECONDS", "FIRST_TOKEN_SECONDS", "CHUNK_SECONDS"):
        monkeypatch.setattr(simulated, name, 0)
    monkeypatch.setattr(simulated, "EMBED_SECONDS", 0)
    monkeypatch.setattr(simulated, "RERANK_SECONDS", 0)


async def _step(messages: list[dict[str, Any]], tools: list[dict[str, Any]] = TOOLS) -> Any:
    """The streamed step's one content block, rebuilt from the events, and its stop reason."""
    opened = await SimulatedPlatform().stream("m", {"messages": messages, "tools": tools})
    assert opened.request_id and opened.request_id.startswith("simulated-")
    events = [event async for event in opened.events]
    assert events[0]["type"] == "message_start"
    assert events[-1]["type"] == "message_stop"
    block = dict(next(e for e in events if e["type"] == "content_block_start")["content_block"])
    deltas = [e["delta"] for e in events if e["type"] == "content_block_delta"]
    if block["type"] == "tool_use":
        block["input"] = json.loads("".join(d["partial_json"] for d in deltas))
    else:
        block["text"] = "".join(d["text"] for d in deltas).strip()
    stop = next(e for e in events if e["type"] == "message_delta")
    assert stop["usage"] == {"output_tokens": 0}
    return block, stop["delta"]["stop_reason"]


async def test_structured_output_gets_the_smallest_valid_object() -> None:
    schema = {
        "type": "object",
        "properties": {
            "intent": {"type": "string", "enum": ["order_status", "other"]},
            "confidence": {"type": "number"},
            "language": {"type": "string"},
            "abusive": {"type": "boolean"},
        },
        "required": ["intent", "confidence", "language", "abusive"],
    }
    params = {"output_config": {"format": {"type": "json_schema", "schema": schema}}}

    completion = await SimulatedPlatform().create("m", params)

    text = completion.message["content"][0]["text"]
    assert json.loads(text) == {
        "intent": "order_status",
        "confidence": 0.9,
        "language": "en",
        "abusive": False,
    }
    assert completion.message["usage"] == {"input_tokens": 0, "output_tokens": 0}


async def test_an_order_number_and_email_verify_then_get_the_order() -> None:
    asked = [{"role": "user", "content": "Where is LO-101734? I'm ada.lee.7@example.com"}]

    verify, stop = await _step(asked)

    assert verify["name"] == "verify_order" and stop == "tool_use"
    assert verify["input"] == {"order_id": "LO-101734", "email": "ada.lee.7@example.com"}

    result = [{"type": "tool_result", "tool_use_id": verify["id"], "content": "verified"}]
    get, _ = await _step(
        [*asked, {"role": "assistant", "content": [verify]}, {"role": "user", "content": result}]
    )

    assert get["name"] == "get_order" and get["input"] == {"order_id": "LO-101734"}


async def test_other_messages_search_the_help_center_then_reply() -> None:
    asked = [{"role": "user", "content": [{"type": "text", "text": "Can I return a tent?"}]}]

    search, _ = await _step(asked)

    assert search["name"] == "search_knowledge_base"
    assert search["input"] == {"query": "Can I return a tent?"}

    result = [{"type": "tool_result", "tool_use_id": search["id"], "content": "sections"}]
    reply, stop = await _step(
        [*asked, {"role": "assistant", "content": [search]}, {"role": "user", "content": result}]
    )

    assert reply == {"type": "text", "text": simulated.REPLY} and stop == "end_turn"


async def test_without_tools_it_replies() -> None:
    reply, stop = await _step([{"role": "user", "content": "Hello"}], tools=[])

    assert reply["type"] == "text" and stop == "end_turn"


async def test_embeddings_are_unit_vectors_fixed_by_the_text() -> None:
    platform = SimulatedRetrievalPlatform()

    first = await platform.embed("m", ["tent", "stove"], input_type="query", dimensions=8)
    again = await platform.embed("m", ["tent"], input_type="query", dimensions=8)

    assert first.vectors[0] == again.vectors[0] != first.vectors[1]
    assert math.isclose(sum(v * v for v in first.vectors[0]), 1.0)
    assert first.total_tokens == 0


async def test_rerank_keeps_the_order_given() -> None:
    ranking = await SimulatedRetrievalPlatform().rerank("m", "q", ["a", "b", "c"], top_k=2)

    assert [index for index, _ in ranking.results] == [0, 1]
    assert ranking.results[0][1] > ranking.results[1][1]
