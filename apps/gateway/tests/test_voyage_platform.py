"""The Voyage platform over a mock HTTP transport: request bodies, response parsing, and how
API errors map to retryable and non-retryable platform errors."""

import json
from collections.abc import Callable
from typing import Any

import httpx2
import pytest

from chargeresolve_gateway.platforms.base import PlatformError
from chargeresolve_gateway.platforms.voyage import VoyagePlatform

pytestmark = pytest.mark.anyio


def _platform(handler: Callable[[httpx2.Request], httpx2.Response]) -> VoyagePlatform:
    client = httpx2.AsyncClient(
        transport=httpx2.MockTransport(handler), base_url="http://voyage.test/v1"
    )
    return VoyagePlatform(client)


def _ok(
    body: dict[str, Any], sent: list[Any] | None = None
) -> Callable[[httpx2.Request], httpx2.Response]:
    """Answer 200 with `body`, appending each request body to `sent`."""

    def handler(request: httpx2.Request) -> httpx2.Response:
        if sent is not None:
            sent.append(json.loads(request.content))
        return httpx2.Response(200, json=body, headers={"x-request-id": "req_v1"})

    return handler


async def test_embed_sends_input_type_and_dimension_and_keeps_order() -> None:
    sent: list[Any] = []
    handler = _ok(
        {
            "data": [{"embedding": [0.2], "index": 1}, {"embedding": [0.1], "index": 0}],
            "model": "voyage-4",
            "usage": {"total_tokens": 7},
        },
        sent,
    )

    result = await _platform(handler).embed(
        "voyage-4", ["a", "b"], input_type="document", dimensions=1024
    )

    assert sent == [
        {
            "input": ["a", "b"],
            "model": "voyage-4",
            "input_type": "document",
            "output_dimension": 1024,
        }
    ]
    assert (result.vectors, result.total_tokens, result.request_id) == (
        [[0.1], [0.2]],
        7,
        "req_v1",
    )


async def test_rerank_returns_index_and_score_best_first() -> None:
    sent: list[Any] = []
    handler = _ok(
        {
            "data": [{"relevance_score": 0.9, "index": 2}, {"relevance_score": 0.4, "index": 0}],
            "usage": {"total_tokens": 30},
        },
        sent,
    )

    result = await _platform(handler).rerank("rerank-3", "tent", ["a", "b", "c"], top_k=2)

    assert sent[0]["top_k"] == 2
    assert result.results == [(2, 0.9), (0, 0.4)]
    assert result.total_tokens == 30


async def test_missing_embeddings_are_a_server_error() -> None:
    handler = _ok({"data": [{"embedding": [0.1], "index": 0}], "usage": {"total_tokens": 1}})

    with pytest.raises(PlatformError) as caught:
        await _platform(handler).embed("voyage-4", ["a", "b"], input_type="query", dimensions=8)

    assert caught.value.kind == "server_error"


@pytest.mark.parametrize(
    ("status", "kind", "retryable"),
    [
        (400, "invalid_request", False),
        (401, "authentication", False),
        (429, "rate_limited", True),
        (500, "server_error", True),
        (503, "server_error", True),
    ],
)
async def test_status_errors(status: int, kind: str, retryable: bool) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            status, json={"detail": "nope"}, headers={"retry-after": "2", "x-request-id": "r1"}
        )

    with pytest.raises(PlatformError) as caught:
        await _platform(handler).rerank("rerank-3", "q", ["d"], top_k=None)

    error = caught.value
    assert (error.kind, error.retryable, error.status, error.request_id) == (
        kind,
        retryable,
        status,
        "r1",
    )
    assert error.retry_after_s == 2


async def test_bad_key_message() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"detail": "Provided API key is invalid."})

    with pytest.raises(PlatformError, match="Invalid or expired Voyage API key"):
        await _platform(handler).embed("voyage-4", ["a"], input_type="query", dimensions=8)


async def test_connection_error() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused")

    with pytest.raises(PlatformError) as caught:
        await _platform(handler).embed("voyage-4", ["a"], input_type="query", dimensions=8)

    assert (caught.value.kind, caught.value.retryable) == ("connection", True)
