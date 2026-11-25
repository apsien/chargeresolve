"""The Bedrock platform with the real SDK over a mock HTTP transport: the model's inference
profile, the request id, and how Bedrock's errors map to platform errors."""

import json
from collections.abc import Callable
from typing import Any

import anthropic
import httpx2
import pytest

from chargeresolve_gateway.platforms.base import PlatformError
from chargeresolve_gateway.platforms.bedrock import BedrockPlatform

pytestmark = pytest.mark.anyio

PARAMS = {
    "max_tokens": 50,
    "messages": [{"role": "user", "content": "Hi"}],
    "output_config": {"effort": "low"},
}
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


def _platform(handler: Callable[[httpx2.Request], httpx2.Response]) -> BedrockPlatform:
    client = anthropic.AsyncAnthropicBedrock(
        aws_region="us-east-2",
        aws_access_key="test-key",
        aws_secret_key="test-secret",
        base_url="http://bedrock.test",
        max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
    )
    return BedrockPlatform(client)


def _error(status: int, error_type: str) -> httpx2.Response:
    return httpx2.Response(
        status,
        json={"message": "nope"},
        headers={"x-amzn-requestid": "aws_err", "x-amzn-errortype": error_type},
    )


async def test_create_calls_the_global_inference_profile() -> None:
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(200, json=MESSAGE, headers={"x-amzn-requestid": "aws_123"})

    completion = await _platform(handler).create("claude-haiku-5-5", PARAMS)

    assert completion.message["content"][0]["text"] == "Hello"
    assert completion.request_id == "aws_123"
    assert sent[0].url.path == "/model/global.anthropic.claude-haiku-5-5/invoke"
    body: dict[str, Any] = json.loads(sent[0].content)
    assert body["output_config"] == {"effort": "low"}
    assert "authorization" in sent[0].headers  # signed with the AWS credentials


@pytest.mark.parametrize(
    ("status", "error_type", "kind", "retryable"),
    [
        (429, "ThrottlingException", "rate_limited", True),
        (424, "ModelErrorException", "server_error", True),
        (500, "InternalServerException", "server_error", True),
        (503, "ServiceUnavailableException", "server_error", True),
        (400, "ValidationException", "invalid_request", False),
        (403, "AccessDeniedException", "permission", False),
        (404, "ResourceNotFoundException", "not_found", False),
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
    assert caught.value.request_id == "aws_err"


async def test_stream_opening_error_is_mapped() -> None:
    platform = _platform(lambda _: _error(429, "ThrottlingException"))

    with pytest.raises(PlatformError) as caught:
        await platform.stream("claude-haiku-5-5", PARAMS)

    assert (caught.value.kind, caught.value.request_id) == ("rate_limited", "aws_err")


async def test_connection_failure_is_retryable() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    with pytest.raises(PlatformError, match="Could not reach Bedrock") as caught:
        await _platform(handler).create("claude-haiku-5-5", PARAMS)

    assert (caught.value.kind, caught.value.retryable) == ("connection", True)
