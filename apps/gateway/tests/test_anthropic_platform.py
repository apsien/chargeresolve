"""The Anthropic platform with the real SDK over a mock HTTP transport: response parsing
and how API errors map to retryable and non-retryable platform errors."""

import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import pytest

from chargeresolve_gateway.platforms.anthropic import AnthropicPlatform
from chargeresolve_gateway.platforms.base import PlatformError

pytestmark = pytest.mark.anyio

PARAMS = {"max_tokens": 50, "messages": [{"role": "user", "content": "Hi"}]}
MESSAGE = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "claude-haiku-5-5",
    "content": [{"type": "text", "text": "Hello"}],
    "stop_reason": "end_turn",
    "stop_sequence": None,
    "usage": {"input_tokens": 5, "output_tokens": 2},
}


def _platform(handler: Callable[[httpx2.Request], httpx2.Response]) -> AnthropicPlatform:
    client = anthropic.AsyncAnthropic(
        api_key="test-key",
        base_url="http://anthropic.test",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    return AnthropicPlatform(client)


def _error(status: int, error_type: str, headers: dict[str, str] | None = None) -> httpx2.Response:
    body = {"type": "error", "error": {"type": error_type, "message": "nope"}}
    return httpx2.Response(status, json=body, headers={"request-id": "req_err", **(headers or {})})


async def test_create_returns_message_and_request_id() -> None:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(200, json=MESSAGE, headers={"request-id": "req_123"})

    completion = await _platform(handler).create("claude-haiku-5-5", PARAMS)

    assert completion.message["content"][0]["text"] == "Hello"
    assert completion.request_id == "req_123"
    assert sent[0]["model"] == "claude-haiku-5-5"


@pytest.mark.parametrize(
    ("status", "error_type", "kind", "retryable"),
    [
        (429, "rate_limit_error", "rate_limited", True),
        (529, "overloaded_error", "overloaded", True),
        (500, "api_error", "server_error", True),
        (400, "invalid_request_error", "invalid_request", False),
        (401, "authentication_error", "authentication", False),
        (404, "not_found_error", "not_found", False),
    ],
)
async def test_status_errors_are_classified(
    status: int, error_type: str, kind: str, retryable: bool
) -> None:
    platform = _platform(lambda _: _error(status, error_type))

    with pytest.raises(PlatformError) as caught:
        await platform.create("claude-haiku-5-5", PARAMS)

    assert (caught.value.kind, caught.value.retryable) == (kind, retryable)
    assert caught.value.status == status
    assert caught.value.request_id == "req_err"


async def test_retry_after_header_is_read() -> None:
    platform = _platform(lambda _: _error(429, "rate_limit_error", {"retry-after": "7"}))

    with pytest.raises(PlatformError) as caught:
        await platform.create("claude-haiku-5-5", PARAMS)

    assert caught.value.retry_after_s == 7


async def test_bad_key_gets_a_clear_message() -> None:
    platform = _platform(lambda _: _error(401, "authentication_error"))

    with pytest.raises(PlatformError, match="Invalid or expired Anthropic API key"):
        await platform.create("claude-haiku-5-5", PARAMS)


async def test_connection_failure_is_retryable() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    with pytest.raises(PlatformError) as caught:
        await _platform(handler).create("claude-haiku-5-5", PARAMS)

    assert (caught.value.kind, caught.value.retryable) == ("connection", True)


def _sse(*events: dict[str, Any]) -> bytes:
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()


async def test_stream_yields_events_then_maps_a_mid_stream_error() -> None:
    body = _sse(
        {"type": "message_start", "message": {**MESSAGE, "content": [], "stop_reason": None}},
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi"}},
        {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
    )

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            content=body,
            headers={"content-type": "text/event-stream", "request-id": "req_s"},
        )

    opened = await _platform(handler).stream("claude-haiku-5-5", PARAMS)
    received = []
    with pytest.raises(PlatformError) as caught:
        async for event in opened.events:
            received.append(event["type"])

    assert opened.request_id == "req_s"
    assert received == ["message_start", "content_block_start", "content_block_delta"]
    assert (caught.value.kind, caught.value.retryable) == ("overloaded", True)
    await opened.close()
