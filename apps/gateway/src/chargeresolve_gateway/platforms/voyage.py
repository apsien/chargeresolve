"""Embeddings and reranking via the Voyage AI REST API (https://docs.voyageai.com)."""

from typing import Any

import httpx2

from chargeresolve_gateway.platforms.base import (
    Embeddings,
    ErrorKind,
    InputType,
    PlatformError,
    Ranking,
    retry_after_seconds,
)

BASE_URL = "https://api.voyageai.com/v1"

_KIND_BY_STATUS: dict[int, ErrorKind] = {
    400: "invalid_request",
    401: "authentication",
    403: "permission",
    404: "not_found",
    413: "invalid_request",
    422: "invalid_request",
    429: "rate_limited",
}


class VoyagePlatform:
    name = "voyage"

    def __init__(self, client: httpx2.AsyncClient):
        """`client` carries the base URL and the Authorization header; the executor applies
        timeouts and retries."""
        self._client = client

    async def embed(
        self, model: str, texts: list[str], *, input_type: InputType, dimensions: int
    ) -> Embeddings:
        body = {
            "input": texts,
            "model": model,
            "input_type": input_type,
            "output_dimension": dimensions,
        }
        data, request_id = await self._post("/embeddings", body)
        try:
            items = sorted(data["data"], key=lambda item: item["index"])
            vectors = [item["embedding"] for item in items]
            total_tokens = data["usage"]["total_tokens"]
        except (KeyError, TypeError) as exc:
            raise _unexpected(exc, request_id) from exc
        if len(vectors) != len(texts):
            raise PlatformError(
                f"Voyage returned {len(vectors)} embeddings for {len(texts)} texts",
                kind="server_error",
                request_id=request_id,
            )
        return Embeddings(vectors=vectors, total_tokens=total_tokens, request_id=request_id)

    async def rerank(
        self, model: str, query: str, documents: list[str], *, top_k: int | None
    ) -> Ranking:
        body: dict[str, Any] = {"query": query, "documents": documents, "model": model}
        if top_k is not None:
            body["top_k"] = top_k
        data, request_id = await self._post("/rerank", body)
        try:
            results = [(item["index"], item["relevance_score"]) for item in data["data"]]
            total_tokens = data["usage"]["total_tokens"]
        except (KeyError, TypeError) as exc:
            raise _unexpected(exc, request_id) from exc
        return Ranking(results=results, total_tokens=total_tokens, request_id=request_id)

    async def _post(self, path: str, body: dict[str, Any]) -> tuple[Any, str | None]:
        try:
            response = await self._client.post(path, json=body)
        except httpx2.TimeoutException as exc:
            raise PlatformError("Voyage API request timed out", kind="timeout") from exc
        except httpx2.HTTPError as exc:
            raise PlatformError(
                f"Could not reach the Voyage API: {exc!r}", kind="connection"
            ) from exc
        request_id = response.headers.get("x-request-id")
        if response.status_code != 200:
            raise _status_error(response, request_id)
        try:
            return response.json(), request_id
        except ValueError as exc:
            raise _unexpected(exc, request_id) from exc


def _status_error(response: httpx2.Response, request_id: str | None) -> PlatformError:
    status = response.status_code
    kind = _KIND_BY_STATUS.get(status) or ("server_error" if status >= 500 else "invalid_request")
    try:
        detail = response.json().get("detail") or response.text
    except (ValueError, AttributeError):
        detail = response.text
    message = f"Voyage API returned {status}: {detail}"
    if kind == "authentication":
        message = f"Invalid or expired Voyage API key ({detail})"
    return PlatformError(
        message,
        kind=kind,
        status=status,
        retry_after_s=retry_after_seconds(response.headers.get("retry-after")),
        request_id=request_id,
    )


def _unexpected(exc: Exception, request_id: str | None) -> PlatformError:
    return PlatformError(
        f"Voyage API returned an unexpected payload: {exc!r}",
        kind="server_error",
        request_id=request_id,
    )
