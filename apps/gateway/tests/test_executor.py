"""Executor behaviour against a scripted fake platform: retries, timeouts, fallbacks,
circuit breaking, refusals, and streaming failures."""

from typing import Any

import pytest
from gateway_fakes import (
    HANG,
    FakePlatform,
    Harness,
    make_harness,
    message,
    overloaded,
    stream_events,
)

from chargeresolve_gateway.config import Target
from chargeresolve_gateway.executor import (
    CallContext,
    GatewayError,
    StreamDone,
    StreamEvent,
    StreamFailed,
    StreamItem,
)
from chargeresolve_gateway.platforms.base import PlatformError

pytestmark = pytest.mark.anyio

CONTEXT = CallContext(tenant_id="larkfield-outdoor")
REQUEST = {"messages": [{"role": "user", "content": "Hi"}]}


async def _stream(harness: Harness, request: dict[str, Any] = REQUEST) -> list[StreamItem]:
    return [item async for item in harness.executor.stream("test", request, CONTEXT)]


async def test_success_returns_message_and_meters_cost() -> None:
    harness = make_harness({"model-a": [message(input_tokens=1000, output_tokens=500)]})

    result = await harness.executor.generate("test", REQUEST, CONTEXT)

    assert result.message["content"][0]["text"] == "Hello"
    record = result.record
    assert (record.outcome, record.model, record.attempts, record.fallback_used) == (
        "ok",
        "model-a",
        1,
        False,
    )
    assert str(record.cost_usd) == "0.002000"  # 1000 x $1 + 500 x $2 per million
    assert harness.metered == [record]


async def test_route_sets_model_effort_and_default_max_tokens() -> None:
    harness = make_harness({"model-a": [message()]})
    request = {**REQUEST, "output_config": {"format": {"type": "json_schema"}}}

    await harness.executor.generate("test", request, CONTEXT)

    model, params = harness.platform.calls[0]
    assert model == "model-a"
    assert params["max_tokens"] == 256
    assert params["output_config"] == {"format": {"type": "json_schema"}, "effort": "low"}
    assert params["messages"] == REQUEST["messages"]


async def test_retryable_error_is_retried_with_backoff() -> None:
    harness = make_harness({"model-a": [overloaded(), message()]})

    result = await harness.executor.generate("test", REQUEST, CONTEXT)

    assert result.record.attempts == 2
    assert result.record.model == "model-a"
    assert len(harness.sleeps) == 1
    assert 0 <= harness.sleeps[0] <= 0.5
    assert result.record.fallback_path == [
        {"platform": "anthropic", "model": "model-a", "error": "overloaded", "status": 529}
    ]


async def test_retry_after_is_honoured() -> None:
    rate_limited = PlatformError("slow down", kind="rate_limited", status=429, retry_after_s=3)
    harness = make_harness({"model-a": [rate_limited, message()]})

    await harness.executor.generate("test", REQUEST, CONTEXT)

    assert harness.sleeps == [3]


async def test_long_retry_after_falls_back_without_waiting() -> None:
    rate_limited = PlatformError("slow down", kind="rate_limited", status=429, retry_after_s=60)
    harness = make_harness({"model-a": [rate_limited], "model-b": [message()]})

    result = await harness.executor.generate("test", REQUEST, CONTEXT)

    assert harness.sleeps == []
    assert result.record.model == "model-b"
    assert result.record.fallback_used


async def test_timeout_is_retried() -> None:
    harness = make_harness({"model-a": [HANG, message()]}, timeout_s=0.05)

    result = await harness.executor.generate("test", REQUEST, CONTEXT)

    assert result.record.attempts == 2
    assert result.record.fallback_path[0]["error"] == "timeout"


async def test_falls_back_after_primary_attempts_are_used_up() -> None:
    harness = make_harness({"model-a": [overloaded(), overloaded()], "model-b": [message()]})

    result = await harness.executor.generate("test", REQUEST, CONTEXT)

    assert (result.record.model, result.record.attempts, result.record.fallback_used) == (
        "model-b",
        3,
        True,
    )


async def test_all_targets_failing_is_unavailable_and_metered() -> None:
    harness = make_harness({"model-a": [overloaded()] * 2, "model-b": [overloaded()] * 2})

    with pytest.raises(GatewayError) as caught:
        await harness.executor.generate("test", REQUEST, CONTEXT)

    assert caught.value.kind == "unavailable"
    [record] = harness.metered
    assert (record.outcome, record.attempts, str(record.cost_usd)) == ("unavailable", 4, "0.000000")


async def test_invalid_request_is_not_retried_or_sent_to_fallback() -> None:
    bad = PlatformError("bad request", kind="invalid_request", status=400)
    harness = make_harness({"model-a": [bad], "model-b": [message()]})

    with pytest.raises(GatewayError) as caught:
        await harness.executor.generate("test", REQUEST, CONTEXT)

    assert caught.value.kind == "invalid_request"
    assert len(harness.platform.calls) == 1
    assert harness.metered[0].outcome == "error"


async def test_bad_key_skips_retries_and_tries_the_fallback() -> None:
    bad_key = PlatformError("Invalid or expired key", kind="authentication", status=401)
    harness = make_harness({"model-a": [bad_key], "model-b": [message()]})

    result = await harness.executor.generate("test", REQUEST, CONTEXT)

    assert result.record.model == "model-b"
    assert harness.sleeps == []


BEDROCK_FALLBACK = [
    Target(platform="bedrock", model="model-a"),
    Target(platform="anthropic", model="model-b"),
]


async def test_falls_back_to_the_same_model_on_bedrock() -> None:
    bad_key = PlatformError("Invalid or expired key", kind="authentication", status=401)
    bedrock = FakePlatform(script={"model-a": [message()]}, name="bedrock")
    harness = make_harness({"model-a": [bad_key]}, bedrock=bedrock, fallbacks=BEDROCK_FALLBACK)

    result = await harness.executor.generate("test", REQUEST, CONTEXT)

    assert (result.record.platform, result.record.model) == ("bedrock", "model-a")
    assert result.record.fallback_used
    assert [model for model, _ in bedrock.calls] == ["model-a"]


async def test_bedrock_targets_are_skipped_without_bedrock() -> None:
    harness = make_harness(
        {"model-a": [overloaded()] * 2, "model-b": [message()]}, fallbacks=BEDROCK_FALLBACK
    )

    result = await harness.executor.generate("test", REQUEST, CONTEXT)

    assert (result.record.platform, result.record.model) == ("anthropic", "model-b")
    assert [step["platform"] for step in result.record.fallback_path] == ["anthropic", "anthropic"]


async def test_open_circuit_skips_the_primary() -> None:
    # Three calls each fail twice on model-a: six consecutive failures open its circuit.
    harness = make_harness(
        {"model-a": [overloaded()] * 6, "model-b": [message()] * 4}, max_attempts=2
    )
    for _ in range(3):
        await harness.executor.generate("test", REQUEST, CONTEXT)

    result = await harness.executor.generate("test", REQUEST, CONTEXT)

    assert result.record.attempts == 1
    assert result.record.fallback_path == [
        {"platform": "anthropic", "model": "model-a", "error": "circuit_open"}
    ]


async def test_refusal_is_returned_without_retry() -> None:
    harness = make_harness({"model-a": [message(stop_reason="refusal")]})

    result = await harness.executor.generate("test", REQUEST, CONTEXT)

    assert result.record.outcome == "refused"
    assert len(harness.platform.calls) == 1


async def test_truncation_is_reported() -> None:
    harness = make_harness({"model-a": [message(stop_reason="max_tokens")]})

    result = await harness.executor.generate("test", REQUEST, CONTEXT)

    assert result.record.outcome == "max_tokens"


async def test_unknown_route() -> None:
    harness = make_harness({})

    with pytest.raises(GatewayError) as caught:
        await harness.executor.generate("nope", REQUEST, CONTEXT)

    assert caught.value.kind == "unknown_route"


async def test_stream_relays_events_and_meters_usage() -> None:
    harness = make_harness({"model-a": [stream_events(input_tokens=1000, output_tokens=500)]})

    items = await _stream(harness)

    events = [item.data["type"] for item in items if isinstance(item, StreamEvent)]
    assert events == [
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
        "message_stop",
    ]
    done = items[-1]
    assert isinstance(done, StreamDone)
    assert (done.record.outcome, str(done.record.cost_usd)) == ("ok", "0.002000")
    assert done.record.ttft_ms is not None
    assert harness.metered == [done.record]
    assert harness.platform.closed_streams == 1


async def test_stream_failure_before_first_delta_is_retried() -> None:
    failing = [*stream_events()[:2], overloaded()]
    harness = make_harness({"model-a": [failing, stream_events(text="Second try")]})

    items = await _stream(harness)

    deltas = [
        item.data["delta"]["text"]
        for item in items
        if isinstance(item, StreamEvent) and item.data["type"] == "content_block_delta"
    ]
    assert deltas == ["Second try"]  # nothing from the failed attempt reached the caller
    assert isinstance(items[-1], StreamDone)
    assert items[-1].record.attempts == 2
    assert harness.platform.closed_streams == 2


async def test_stream_slow_first_token_falls_back() -> None:
    slow = [*stream_events()[:1], HANG]
    harness = make_harness({"model-a": [slow, slow], "model-b": [stream_events()]})

    items = await _stream(harness)

    assert isinstance(items[-1], StreamDone)
    assert items[-1].record.model == "model-b"
    assert [entry["error"] for entry in items[-1].record.fallback_path] == ["timeout", "timeout"]


async def test_stream_failure_after_output_is_not_retried() -> None:
    events = stream_events()
    broken = [*events[:3], overloaded()]  # fails after the first text delta
    harness = make_harness({"model-a": [broken, stream_events()]})

    items = await _stream(harness)

    failed = items[-1]
    assert isinstance(failed, StreamFailed)
    assert failed.error.kind == "interrupted"
    assert failed.record is not None
    assert failed.record.outcome == "error"
    assert failed.record.usage.input_tokens == 100  # tokens before the failure are metered
    assert len(harness.platform.calls) == 1


async def test_stream_unavailable_before_output() -> None:
    harness = make_harness({"model-a": [overloaded()] * 2, "model-b": [overloaded()] * 2})

    items = await _stream(harness)

    [failed] = items
    assert isinstance(failed, StreamFailed)
    assert failed.error.kind == "unavailable"


async def test_stream_refusal() -> None:
    harness = make_harness({"model-a": [stream_events(stop_reason="refusal")]})

    items = await _stream(harness)

    assert isinstance(items[-1], StreamDone)
    assert items[-1].record.outcome == "refused"


async def test_stream_closed_by_caller_is_still_metered() -> None:
    harness = make_harness({"model-a": [stream_events()]})
    stream = harness.executor.stream("test", REQUEST, CONTEXT)

    async for item in stream:
        if isinstance(item, StreamEvent) and item.data["type"] == "content_block_delta":
            break
    await stream.aclose()

    [record] = harness.metered
    assert record.outcome == "error"
    assert record.usage.input_tokens == 100
    assert harness.platform.closed_streams == 1


async def test_embed_is_metered_by_input_tokens() -> None:
    harness = make_harness({})

    result = await harness.executor.embed("embed", ["red tent", "blue tent"], "document", CONTEXT)

    assert result.vectors == [[8.0, 9.0, 10.0, 11.0], [9.0, 10.0, 11.0, 12.0]]
    assert (result.record.model, result.record.usage.input_tokens) == ("embed-a", 4)
    assert str(result.record.cost_usd) == "0.000004"
    assert harness.metered == [result.record]


async def test_embed_is_retried() -> None:
    harness = make_harness({"embed-a": [overloaded()]})

    result = await harness.executor.embed("embed", ["tent"], "query", CONTEXT)

    assert result.record.attempts == 2
    assert len(harness.retrieval.calls) == 2


async def test_rerank_failure_is_unavailable_and_metered() -> None:
    harness = make_harness({"rerank-a": [overloaded(), overloaded()]})

    with pytest.raises(GatewayError) as caught:
        await harness.executor.rerank("rerank", "tent", ["a", "b"], None, CONTEXT)

    assert caught.value.kind == "unavailable"
    assert harness.metered[0].outcome == "unavailable"


async def test_route_must_match_the_call_kind() -> None:
    harness = make_harness({})

    with pytest.raises(GatewayError) as caught:
        await harness.executor.embed("test", ["tent"], "query", CONTEXT)

    assert caught.value.kind == "unknown_route"
    assert harness.metered == []
