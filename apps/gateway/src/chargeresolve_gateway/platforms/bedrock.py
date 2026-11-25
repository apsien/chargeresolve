"""Claude via Amazon Bedrock, through the Anthropic SDK's Bedrock client (the same Messages API).

Routes name models as on the Anthropic API; they are called through Bedrock's global
cross-Region inference profiles (`global.anthropic.<model>`), priced like the Anthropic API,
so pricing.yaml applies to both. Credentials come from the standard AWS chain: the ECS
task's role in AWS, `aws login` locally.
"""

from collections.abc import AsyncIterator
from typing import Any

import anthropic

from chargeresolve_gateway.platforms.anthropic import to_platform_error
from chargeresolve_gateway.platforms.base import Completion, OpenStream, PlatformError

REQUEST_ID_HEADER = "x-amzn-requestid"


def model_id(model: str) -> str:
    return f"global.anthropic.{model}"


class BedrockPlatform:
    name = "bedrock"

    def __init__(self, client: anthropic.AsyncAnthropicBedrock):
        """`client` must be created with max_retries=0; the executor retries."""
        self._client = client

    async def create(self, model: str, params: dict[str, Any]) -> Completion:
        try:
            raw = await self._client.messages.with_raw_response.create(
                model=model_id(model), **params
            )
        except anthropic.APIError as exc:
            raise _to_platform_error(exc) from exc
        message = await raw.parse()
        return Completion(
            message=message.to_dict(mode="json"), request_id=raw.headers.get(REQUEST_ID_HEADER)
        )

    async def stream(self, model: str, params: dict[str, Any]) -> OpenStream:
        try:
            stream = await self._client.messages.create(
                model=model_id(model), stream=True, **params
            )
        except anthropic.APIError as exc:
            raise _to_platform_error(exc) from exc

        async def events() -> AsyncIterator[dict[str, Any]]:
            try:
                async for event in stream:
                    yield event.to_dict(mode="json")
            except anthropic.APIError as exc:
                raise _to_platform_error(exc) from exc

        return OpenStream(
            events=events(),
            close=stream.close,
            request_id=stream.response.headers.get(REQUEST_ID_HEADER),
        )


def _to_platform_error(exc: anthropic.APIError) -> PlatformError:
    if isinstance(exc, anthropic.APITimeoutError):
        return PlatformError("Bedrock request timed out", kind="timeout")
    if isinstance(exc, anthropic.APIConnectionError):
        return PlatformError(f"Could not reach Bedrock: {exc}", kind="connection")
    if not isinstance(exc, anthropic.APIStatusError):
        return to_platform_error(exc)
    request_id = exc.response.headers.get(REQUEST_ID_HEADER)
    if exc.status_code == 424:  # ModelErrorException: the model failed to answer
        return PlatformError(
            f"Bedrock model error ({exc})", kind="server_error", status=424, request_id=request_id
        )
    error = to_platform_error(exc)
    error.request_id = request_id
    return error
