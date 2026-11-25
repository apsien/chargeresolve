"""Claude via the Anthropic API."""

from collections.abc import AsyncIterator
from typing import Any

import anthropic

from chargeresolve_gateway.platforms.base import (
    Completion,
    ErrorKind,
    OpenStream,
    PlatformError,
    retry_after_seconds,
)

# Error types sent in the body (also mid-stream, where the HTTP status is 200).
_KIND_BY_TYPE: dict[str, ErrorKind] = {
    "rate_limit_error": "rate_limited",
    "overloaded_error": "overloaded",
    "api_error": "server_error",
    "timeout_error": "timeout",
    "invalid_request_error": "invalid_request",
    "authentication_error": "authentication",
    "permission_error": "permission",
    "not_found_error": "not_found",
}

_KIND_BY_STATUS: dict[int, ErrorKind] = {
    400: "invalid_request",
    401: "authentication",
    403: "permission",
    404: "not_found",
    408: "timeout",
    409: "server_error",
    413: "invalid_request",
    422: "invalid_request",
    429: "rate_limited",
    529: "overloaded",
}


class AnthropicPlatform:
    name = "anthropic"

    def __init__(self, client: anthropic.AsyncAnthropic):
        """`client` must be created with max_retries=0; the executor retries."""
        self._client = client

    async def create(self, model: str, params: dict[str, Any]) -> Completion:
        try:
            message = await self._client.messages.create(model=model, **params)
        except anthropic.APIError as exc:
            raise to_platform_error(exc) from exc
        return Completion(message=message.to_dict(mode="json"), request_id=message._request_id)

    async def stream(self, model: str, params: dict[str, Any]) -> OpenStream:
        try:
            stream = await self._client.messages.create(model=model, stream=True, **params)
        except anthropic.APIError as exc:
            raise to_platform_error(exc) from exc

        async def events() -> AsyncIterator[dict[str, Any]]:
            try:
                async for event in stream:
                    yield event.to_dict(mode="json")
            except anthropic.APIError as exc:
                raise to_platform_error(exc) from exc

        return OpenStream(
            events=events(),
            close=stream.close,
            request_id=stream.response.headers.get("request-id"),
        )


def to_platform_error(exc: anthropic.APIError) -> PlatformError:
    if isinstance(exc, anthropic.APITimeoutError):
        return PlatformError("Anthropic API request timed out", kind="timeout")
    if isinstance(exc, anthropic.APIConnectionError):
        return PlatformError(f"Could not reach the Anthropic API: {exc}", kind="connection")
    if not isinstance(exc, anthropic.APIStatusError):
        return PlatformError(f"Unexpected Anthropic API error: {exc}", kind="server_error")

    kind = _KIND_BY_TYPE.get(exc.type or "") or _KIND_BY_STATUS.get(exc.status_code)
    if kind is None:
        kind = "server_error" if exc.status_code >= 500 else "invalid_request"
    message = exc.api_message or str(exc)
    if kind == "authentication":
        message = f"Invalid or expired Anthropic API key ({message})"
    return PlatformError(
        message,
        kind=kind,
        status=exc.status_code,
        retry_after_s=retry_after_seconds(exc.response.headers.get("retry-after")),
        request_id=exc.request_id,
    )
