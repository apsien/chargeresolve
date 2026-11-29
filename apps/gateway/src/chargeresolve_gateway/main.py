"""LLM gateway service: every model call from ChargeResolve goes through here.

POST /v1/generate         one response
POST /v1/generate/stream  Server-Sent Events: the model's events, then gateway.done or
                          gateway.error
POST /v1/embed            vectors for texts, served from the embedding cache where possible
POST /v1/rerank           documents ordered by relevance to a query

Callers send the service key (GATEWAY_API_KEY) as `Authorization: Bearer <key>`, and a
tenant the gateway knows (config/merchants/<id>/gateway.yaml).
"""

import json
import logging
import secrets
import uuid
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import anthropic
import httpx2
import redis.asyncio as redis
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from opentelemetry import propagate, trace
from opentelemetry.context import Context
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.types import ASGIApp, Receive, Scope, Send

import chargeresolve_telemetry as telemetry
from chargeresolve_gateway.config import load_config, load_tenants
from chargeresolve_gateway.embeddings import (
    CachedEmbedder,
    EmbeddingCache,
    NoCache,
    RedisEmbeddingCache,
)
from chargeresolve_gateway.executor import (
    CallContext,
    CallRecord,
    Executor,
    GatewayError,
    StreamDone,
    StreamEvent,
    StreamFailed,
    StreamItem,
)
from chargeresolve_gateway.limits import BudgetGuard, MeteredSpend, RedisRateLimiter
from chargeresolve_gateway.metering import MeteringWriter
from chargeresolve_gateway.platforms import voyage
from chargeresolve_gateway.platforms.anthropic import AnthropicPlatform
from chargeresolve_gateway.platforms.base import InputType, Platform, RetrievalPlatform
from chargeresolve_gateway.platforms.bedrock import BedrockPlatform
from chargeresolve_gateway.platforms.simulated import SimulatedPlatform, SimulatedRetrievalPlatform
from chargeresolve_gateway.settings import Settings
from chargeresolve_pii import logs

ERROR_STATUS = {
    "unknown_route": 404,
    "unknown_tenant": 403,
    "invalid_request": 400,
    "budget_exceeded": 429,
    "rate_limited": 429,
    "unavailable": 503,
    "interrupted": 502,
}

logger = logging.getLogger(__name__)


class ServiceKey:
    """Calls to /v1/ need ChargeResolve's service key (Authorization: Bearer). Plain ASGI rather
    than an http middleware, which adds work to every chunk of a stream."""

    def __init__(self, app: ASGIApp, key: str):
        self._app = app
        self._expected = f"Bearer {key}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/v1/"):
            sent = next((v for k, v in scope["headers"] if k == b"authorization"), b"")
            if not secrets.compare_digest(sent, self._expected):
                refused = JSONResponse(
                    {"error": {"type": "unauthorized", "message": "Missing or wrong service key"}},
                    status_code=401,
                )
                await refused(scope, receive, send)
                return
        await self._app(scope, receive, send)


NonEmptyStr = Annotated[str, StringConstraints(min_length=1)]


class CallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    route: str
    tenant_id: str
    conversation_id: uuid.UUID | None = None
    trace_id: str | None = None
    dispute_id: str | None = None  # the dispute the call serves, for the budget per dispute
    # Names to mask in what goes to Langfuse (never in what goes to the model); not stored.
    mask: list[str] = []

    def context(self, request: Request) -> CallContext:
        return CallContext(
            tenant_id=self.tenant_id,
            conversation_id=self.conversation_id,
            trace_id=self.trace_id,
            dispute_id=self.dispute_id,
            mask=tuple(self.mask),
            parent=_caller(request),
        )


class GenerateRequest(CallRequest):
    request: dict[str, Any]  # Messages API parameters, without model or stream

    @field_validator("request")
    @classmethod
    def _route_sets_model(cls, value: dict[str, Any]) -> dict[str, Any]:
        reserved = sorted({"model", "stream"} & value.keys())
        if reserved:
            raise ValueError(f"{reserved} are set by the gateway, not the caller")
        if not value.get("messages"):
            raise ValueError("messages is required")
        return value


class EmbedRequest(CallRequest):
    input_type: InputType
    # Small enough to stay under the provider's per-request token limit with large chunks.
    texts: list[NonEmptyStr] = Field(min_length=1, max_length=128)


class RerankRequest(CallRequest):
    query: NonEmptyStr
    documents: list[NonEmptyStr] = Field(min_length=1, max_length=1000)
    top_k: int | None = Field(default=None, ge=1)


def create_app(
    settings: Settings | None = None,
    executor: Executor | None = None,
    embedding_cache: EmbeddingCache | None = None,
) -> FastAPI:
    """Pass `executor` (and optionally `embedding_cache`) to use ready-made ones (tests);
    otherwise they are built at startup. Calls need `settings.gateway_api_key` when it's
    set; without one, only a ready-made executor starts (tests)."""
    logs.install()  # prohibited data removed, emails and phones masked
    settings = settings or Settings()
    api_key = settings.gateway_api_key

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if executor is not None:
            app.state.executor = executor
            app.state.embedder = CachedEmbedder(executor, embedding_cache or NoCache())
            yield
            return
        if api_key is None:
            raise RuntimeError("GATEWAY_API_KEY is not set: add it to .env (see .env.example)")
        config = load_config(settings.routes_file, settings.pricing_file)
        tenants = load_tenants(settings.tenants_dir, config)
        # Ten kept open.
        engine = create_async_engine(
            settings.database_url, pool_pre_ping=True, pool_size=10, max_overflow=10
        )
        telemetry.instrument_engine(engine)
        anthropic_key = settings.anthropic_api_key
        anthropic_client = anthropic.AsyncAnthropic(
            api_key=anthropic_key.get_secret_value() if anthropic_key else None,
            max_retries=0,
            # Its own spans, metadata only: an option, even empty, means no environment variable
            # can make them record prompts and completions unmasked.
            open_telemetry={},
        )
        platforms: dict[str, Platform] = {"anthropic": AnthropicPlatform(anthropic_client)}
        bedrock_client = None
        if settings.bedrock_region is not None:
            bedrock_client = anthropic.AsyncAnthropicBedrock(
                aws_region=settings.bedrock_region,
                max_retries=0,
                open_telemetry={},
            )
            platforms["bedrock"] = BedrockPlatform(bedrock_client)
        voyage_key = settings.voyage_api_key
        voyage_client = httpx2.AsyncClient(
            base_url=voyage.BASE_URL,
            headers={"Authorization": f"Bearer {voyage_key.get_secret_value()}"}
            if voyage_key
            else {},
            timeout=None,  # the executor applies each route's timeout
        )
        retrieval_platforms: dict[str, RetrievalPlatform] = {
            "voyage": voyage.VoyagePlatform(voyage_client)
        }
        if settings.simulated_platforms:
            logger.warning("Simulated platforms: no model is called (load tests only)")
            platforms = {"anthropic": SimulatedPlatform()}
            retrieval_platforms = {"voyage": SimulatedRetrievalPlatform()}
        redis_client = redis.Redis.from_url(settings.redis_url)
        app.state.executor = Executor(
            config,
            platforms,
            MeteringWriter(engine),
            tenants=tenants,
            budgets=BudgetGuard(MeteredSpend(engine)),
            rate_limiter=RedisRateLimiter(redis_client),
            retrieval_platforms=retrieval_platforms,
        )
        app.state.embedder = CachedEmbedder(app.state.executor, RedisEmbeddingCache(redis_client))
        try:
            yield
        finally:
            await anthropic_client.close()
            if bedrock_client is not None:
                await bedrock_client.close()
            await voyage_client.aclose()
            await redis_client.aclose()
            await engine.dispose()

    app = FastAPI(title="ChargeResolve LLM Gateway", lifespan=lifespan)
    telemetry.instrument_app(app)

    if api_key is not None:
        app.add_middleware(ServiceKey, key=api_key.get_secret_value())

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": telemetry.VERSION}

    @app.post("/v1/generate", response_model=None)
    async def generate(body: GenerateRequest, request: Request) -> dict[str, Any] | JSONResponse:
        try:
            result = await request.app.state.executor.generate(
                body.route, body.request, body.context(request)
            )
        except GatewayError as exc:
            return _error_response(exc)
        return {"message": result.message, **_summary(result.record)}

    @app.post("/v1/generate/stream", response_model=None)
    async def generate_stream(
        body: GenerateRequest, request: Request
    ) -> StreamingResponse | JSONResponse:
        items: AsyncGenerator[StreamItem] = request.app.state.executor.stream(
            body.route, body.request, body.context(request)
        )
        # Read until the first event so failures before any output get a proper status code.
        first = await anext(items)
        if isinstance(first, StreamFailed) and first.error.kind != "interrupted":
            await items.aclose()
            return _error_response(first.error)
        return StreamingResponse(_sse(first, items), media_type="text/event-stream")

    @app.post("/v1/embed", response_model=None)
    async def embed(body: EmbedRequest, request: Request) -> dict[str, Any] | JSONResponse:
        embedder: CachedEmbedder = request.app.state.embedder
        try:
            result = await embedder.embed(
                body.route, body.texts, body.input_type, body.context(request)
            )
        except GatewayError as exc:
            return _error_response(exc)
        return {
            "embeddings": result.vectors,
            "model": result.model,
            "cache_hits": result.cache_hits,
            "call": _summary(result.record) if result.record else None,
        }

    @app.post("/v1/rerank", response_model=None)
    async def rerank(body: RerankRequest, request: Request) -> dict[str, Any] | JSONResponse:
        executor: Executor = request.app.state.executor
        try:
            result = await executor.rerank(
                body.route, body.query, body.documents, body.top_k, body.context(request)
            )
        except GatewayError as exc:
            return _error_response(exc)
        return {
            "results": [
                {"index": index, "relevance_score": score} for index, score in result.results
            ],
            **_summary(result.record),
        }

    return app


async def _sse(first: StreamItem, rest: AsyncIterator[StreamItem]) -> AsyncIterator[str]:
    yield _sse_item(first)
    async for item in rest:
        yield _sse_item(item)


def _caller(request: Request) -> Context | None:
    """The caller's trace context (W3C traceparent), when it sent one."""
    context = propagate.extract(request.headers)
    return context if trace.get_current_span(context).get_span_context().is_valid else None


def _sse_item(item: StreamItem) -> str:
    if isinstance(item, StreamEvent):
        return _sse_event(str(item.data.get("type", "message")), item.data)
    if isinstance(item, StreamDone):
        return _sse_event("gateway.done", _summary(item.record))
    error: dict[str, Any] = _error_body(item.error)
    if item.record:
        error.update(_summary(item.record))
    return _sse_event("gateway.error", error)


def _sse_event(name: str, data: dict[str, Any]) -> str:
    return f"event: {name}\ndata: {json.dumps(data)}\n\n"


def _summary(record: CallRecord) -> dict[str, Any]:
    usage = record.usage
    return {
        "call_id": str(record.call_id),
        "outcome": record.outcome,
        "route": record.route,
        "platform": record.platform,
        "model": record.model,
        "attempts": record.attempts,
        "fallback_used": record.fallback_used,
        "usage": {
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cache_creation_input_tokens": usage.cache_creation_input_tokens,
            "cache_read_input_tokens": usage.cache_read_tokens,
        },
        "cost_usd": str(record.cost_usd),
        "latency_ms": record.latency_ms,
        "ttft_ms": record.ttft_ms,
    }


def _error_body(error: GatewayError) -> dict[str, Any]:
    """The error as callers read it; `limit` only for a tenant's limit."""
    body: dict[str, Any] = {"type": error.kind, "message": str(error)}
    if error.limit is not None:
        body["limit"] = error.limit
    return body


def _error_response(error: GatewayError) -> JSONResponse:
    return JSONResponse({"error": _error_body(error)}, status_code=ERROR_STATUS[error.kind])


telemetry.setup("chargeresolve-gateway")
app = create_app()
