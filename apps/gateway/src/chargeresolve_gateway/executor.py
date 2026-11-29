"""Runs a call on a route: each target in turn, with timeouts, retries, and circuit breaking.

Before a call, the tenant must be known (its gateway.yaml), and within its budget and rate
limit; its own route replaces the default where it has one. A refused call isn't metered:
no model was called.

Generate requests are passed to the platform unchanged apart from the route's model, effort,
and default max_tokens. In particular, message history is never edited: models check that
earlier turns are unchanged when thinking blocks are replayed.

Each call is an llm.call span and is counted in the llm.* metrics. A generate
call's span also has its request and completion, masked, for Langfuse (the collector sends
them there and deletes them from what goes to Tempo); embed and rerank calls, only counts.
"""

import asyncio
import functools
import json
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from opentelemetry.context import Context
from opentelemetry.trace import Span, StatusCode, use_span

from chargeresolve_gateway.config import GatewayConfig, Route, RouteKind, Target, TenantSettings
from chargeresolve_gateway.limits import BudgetGuard, LimitReached, RateLimiter
from chargeresolve_gateway.platforms.base import (
    Completion,
    Embeddings,
    InputType,
    OpenStream,
    Platform,
    PlatformError,
    Ranking,
    RetrievalPlatform,
)
from chargeresolve_gateway.pricing import Usage, cost_usd
from chargeresolve_gateway.resilience import CircuitBreakers, RetryPolicy
from chargeresolve_pii.personal import mask
from chargeresolve_pii.prohibited import redact
from chargeresolve_telemetry import METER, TRACER

Outcome = Literal["ok", "refused", "max_tokens", "unavailable", "error"]
GatewayErrorKind = Literal[
    "unknown_route",
    "unknown_tenant",
    "invalid_request",
    "budget_exceeded",
    "rate_limited",
    "unavailable",
    "interrupted",
]


@dataclass(frozen=True)
class CallContext:
    tenant_id: str
    conversation_id: uuid.UUID | None = None
    trace_id: str | None = None
    dispute_id: str | None = None  # the dispute the call serves, for its budget
    mask: tuple[str, ...] = ()  # names to mask in what goes to Langfuse
    # The caller's trace context, when it sent one: llm.call is its child, not the HTTP
    # server span's, so in Langfuse each generation sits under the agent that made it.
    parent: Context | None = field(default=None, compare=False)


@dataclass(frozen=True)
class CallRecord:
    """One gateway call, as written to the metering table."""

    call_id: uuid.UUID
    context: CallContext
    route: str
    platform: str
    model: str
    outcome: Outcome
    attempts: int
    fallback_used: bool
    fallback_path: list[dict[str, Any]]  # failed attempts, in order
    usage: Usage
    cost_usd: Decimal
    latency_ms: int
    ttft_ms: int | None
    provider_request_id: str | None
    started_at: float = 0.0  # wall clock


Meter = Callable[[CallRecord], Awaitable[None]]


class GatewayError(Exception):
    """unknown_route, unknown_tenant, and invalid_request are the caller's to fix;
    budget_exceeded and rate_limited are the tenant's limits; unavailable means every target
    failed; interrupted means a stream failed after output had been sent. `limit` says which
    of the tenant's limits refused the call: daily, monthly, dispute, or rate."""

    def __init__(self, message: str, kind: GatewayErrorKind, limit: str | None = None):
        super().__init__(message)
        self.kind = kind
        self.limit = limit


@dataclass(frozen=True)
class Generated:
    message: dict[str, Any]
    record: CallRecord


@dataclass(frozen=True)
class Embedded:
    vectors: list[list[float]]
    record: CallRecord


@dataclass(frozen=True)
class Reranked:
    results: list[tuple[int, float]]  # (document index, relevance score), best first
    record: CallRecord


@dataclass(frozen=True)
class StreamEvent:
    data: dict[str, Any]


@dataclass(frozen=True)
class StreamDone:
    record: CallRecord


@dataclass(frozen=True)
class StreamFailed:
    error: GatewayError
    record: CallRecord | None


StreamItem = StreamEvent | StreamDone | StreamFailed

_CALLS = METER.create_counter("llm.calls", description="Gateway calls, by outcome")
_TOKENS = METER.create_counter("llm.tokens", description="Tokens, by kind")
_COST = METER.create_counter("llm.cost_usd", description="Cost in USD")
_DURATION = METER.create_histogram("llm.duration", unit="ms", description="A call's duration")
_TTFT = METER.create_histogram("llm.ttft", unit="ms", description="Time to first token")
# Langfuse's names for an observation's kind (its OpenTelemetry attribute mapping).
_OBSERVATION_TYPES: dict[RouteKind, str] = {
    "generate": "generation",
    "embed": "embedding",
    "rerank": "retriever",
}


@dataclass
class _Call:
    """Progress of one call across attempts."""

    route_name: str
    route: Route
    context: CallContext
    started: float
    started_at: float = field(default_factory=time.time)  # wall clock, for Langfuse
    call_id: uuid.UUID = field(default_factory=uuid.uuid4)
    attempts: int = 0
    fallback_path: list[dict[str, Any]] = field(default_factory=list)
    target: Target | None = None
    fallback_used: bool = False

    def failed(self, target: Target, error: str, status: int | None = None) -> None:
        self.target = target
        entry: dict[str, Any] = {"platform": target.platform, "model": target.model, "error": error}
        if status is not None:
            entry["status"] = status
        self.fallback_path.append(entry)


@dataclass
class _StartedStream:
    stream: OpenStream
    prefix: list[dict[str, Any]]  # events read before the first content delta
    ttft_ms: int | None


class Executor:
    def __init__(
        self,
        config: GatewayConfig,
        platforms: Mapping[str, Platform],
        meter: Meter,
        *,
        tenants: Mapping[str, TenantSettings],
        budgets: BudgetGuard | None = None,
        rate_limiter: RateLimiter | None = None,
        retrieval_platforms: Mapping[str, RetrievalPlatform] | None = None,
        breakers: CircuitBreakers | None = None,
        retry: RetryPolicy | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self._config = config
        self._tenants = tenants
        self._budgets = budgets
        self._rate_limiter = rate_limiter
        self._platforms = platforms
        self._retrieval_platforms = retrieval_platforms or {}
        self._meter = meter
        self._breakers = breakers or CircuitBreakers()
        self._retry = retry or RetryPolicy()
        self._sleep = sleep
        self._clock = clock
        self._spans: dict[uuid.UUID, Span] = {}  # by call id, until the call is metered

    def route(self, route_name: str, kind: RouteKind, tenant_id: str) -> Route:
        """The named route for the tenant (its own, or the default), which must serve `kind`
        calls; raises GatewayError for an unknown tenant or route."""
        tenant = self._tenants.get(tenant_id)
        if tenant is None:
            raise GatewayError(f"Unknown tenant {tenant_id!r}", "unknown_tenant")
        route = tenant.routes.get(route_name) or self._config.routes.get(route_name)
        if route is None or route.kind != kind:
            raise GatewayError(f"Unknown {kind} route {route_name!r}", "unknown_route")
        return route

    async def generate(
        self, route_name: str, request: dict[str, Any], context: CallContext
    ) -> Generated:
        call = await self._admit(route_name, "generate", context)
        self._payload(call, "input", request)

        async def attempt(target: Target) -> Completion:
            platform = self._platforms[target.platform]
            return await platform.create(target.model, self._params(call.route, target, request))

        completion = await self._run_metered(call, attempt)

        message = completion.message
        self._payload(call, "output", message.get("content"))
        record = self._record(
            call,
            outcome=_outcome(message.get("stop_reason")),
            usage=Usage.from_api(message.get("usage") or {}),
            ttft_ms=None,
            request_id=completion.request_id,
        )
        await self._finish(record)
        return Generated(message=message, record=record)

    async def stream(
        self, route_name: str, request: dict[str, Any], context: CallContext
    ) -> AsyncGenerator[StreamItem]:
        """Model events as they arrive, then StreamDone, or StreamFailed on failure.

        Attempts are retried or fall back only until the first content delta; after that,
        output has reached the caller and a failure ends the stream (StreamFailed with
        `interrupted`) rather than splicing in a second answer.
        """
        try:
            call = await self._admit(route_name, "generate", context)
        except GatewayError as exc:
            yield StreamFailed(error=exc, record=None)
            return
        self._payload(call, "input", request)

        async def attempt(target: Target) -> _StartedStream:
            platform = self._platforms[target.platform]
            opened = await platform.stream(target.model, self._params(call.route, target, request))
            prefix: list[dict[str, Any]] = []
            try:
                while True:
                    try:
                        event = await anext(opened.events)
                    except StopAsyncIteration:
                        return _StartedStream(opened, prefix, ttft_ms=None)
                    prefix.append(event)
                    if event.get("type") == "content_block_delta":
                        return _StartedStream(opened, prefix, ttft_ms=self._elapsed_ms(call))
            except BaseException:
                await opened.close()
                raise

        route = call.route
        try:
            started = await self._run(call, attempt, route.ttft_timeout_s or route.timeout_s)
        except GatewayError as exc:
            record = self._failure_record(call, exc)
            await self._finish(record)
            yield StreamFailed(error=exc, record=record)
            return

        usage = _StreamUsage()
        failure: GatewayError | None = None
        deadline = self._clock() + route.timeout_s
        try:
            for event in started.prefix:
                usage.add(event)
                yield StreamEvent(event)
            while True:
                try:
                    async with asyncio.timeout(max(deadline - self._clock(), 0)):
                        event = await anext(started.stream.events)
                except StopAsyncIteration:
                    break
                usage.add(event)
                yield StreamEvent(event)
        except PlatformError as exc:
            failure = GatewayError(f"Stream failed after output began: {exc}", "interrupted")
        except TimeoutError:
            failure = GatewayError("Stream exceeded the route timeout", "interrupted")
        finally:
            await started.stream.close()
            # Also reached when the caller disconnects: tokens used so far are still billed.
            self._payload(call, "output", usage.content())
            finished = failure is None and usage.stop_reason is not None
            record = self._record(
                call,
                outcome=_outcome(usage.stop_reason) if finished else "error",
                usage=usage.usage(),
                ttft_ms=started.ttft_ms,
                request_id=started.stream.request_id,
            )
            await self._finish(record)

        if failure:
            yield StreamFailed(error=failure, record=record)
        else:
            yield StreamDone(record=record)

    async def embed(
        self, route_name: str, texts: list[str], input_type: InputType, context: CallContext
    ) -> Embedded:
        call = await self._admit(route_name, "embed", context)
        dimensions = call.route.dimensions
        assert dimensions is not None  # validated in config

        async def attempt(target: Target) -> Embeddings:
            platform = self._retrieval_platforms[target.platform]
            return await platform.embed(
                target.model, texts, input_type=input_type, dimensions=dimensions
            )

        result = await self._run_metered(call, attempt)
        record = self._record(
            call,
            outcome="ok",
            usage=Usage(input_tokens=result.total_tokens),
            ttft_ms=None,
            request_id=result.request_id,
        )
        await self._finish(record)
        return Embedded(vectors=result.vectors, record=record)

    async def rerank(
        self,
        route_name: str,
        query: str,
        documents: list[str],
        top_k: int | None,
        context: CallContext,
    ) -> Reranked:
        call = await self._admit(route_name, "rerank", context)

        async def attempt(target: Target) -> Ranking:
            platform = self._retrieval_platforms[target.platform]
            return await platform.rerank(target.model, query, documents, top_k=top_k)

        result = await self._run_metered(call, attempt)
        record = self._record(
            call,
            outcome="ok",
            usage=Usage(input_tokens=result.total_tokens),
            ttft_ms=None,
            request_id=result.request_id,
        )
        await self._finish(record)
        return Reranked(results=result.results, record=record)

    async def _admit(self, route_name: str, kind: RouteKind, context: CallContext) -> _Call:
        """The call, once the tenant and route are known and its limits allow it."""
        tenant_id = context.tenant_id
        route = self.route(route_name, kind, tenant_id)
        tenant = self._tenants[tenant_id]
        if self._budgets is not None:
            try:
                await self._budgets.check(tenant_id, tenant, context.dispute_id)
            except LimitReached as exc:
                raise GatewayError(str(exc), "budget_exceeded", exc.limit) from exc
        if self._rate_limiter is not None and not await self._rate_limiter.allow(
            tenant_id, tenant.calls_per_minute
        ):
            raise GatewayError(
                f"{tenant_id} is over {tenant.calls_per_minute} calls a minute",
                "rate_limited",
                "rate",
            )
        # A span per call, ended when it's metered; its trace is metered too.
        span = TRACER.start_span(
            "llm.call",
            context=context.parent,
            attributes={
                "route": route_name,
                "kind": kind,
                "langfuse.observation.type": _OBSERVATION_TYPES[kind],
                "langfuse.trace.metadata.tenant": tenant_id,
                "langfuse.observation.metadata.route": route_name,
            },
        )
        if context.conversation_id is not None:  # a conversation's calls, together
            span.set_attribute("langfuse.session.id", str(context.conversation_id))
        trace_id = span.get_span_context().trace_id
        if context.trace_id is None and trace_id:
            context = replace(context, trace_id=format(trace_id, "032x"))
        call = _Call(route_name=route_name, route=route, context=context, started=self._clock())
        self._spans[call.call_id] = span
        return call

    async def _run_metered[T](self, call: _Call, attempt: Callable[[Target], Awaitable[T]]) -> T:
        """`_run`, metering the call if every target fails."""
        try:
            return await self._run(call, attempt, call.route.timeout_s)
        except GatewayError as exc:
            await self._finish(self._failure_record(call, exc))
            raise

    async def _run[T](
        self, call: _Call, attempt: Callable[[Target], Awaitable[T]], timeout_s: float
    ) -> T:
        """Try each target in order; return the first success or raise GatewayError."""
        last_error: PlatformError | None = None
        for index, target in enumerate(call.route.targets):
            if target.platform not in self._platforms and (
                target.platform not in self._retrieval_platforms
            ):
                continue  # not set up here, e.g. Bedrock without an AWS region
            breaker = self._breakers.get(target.platform, target.model)
            for try_number in range(1, call.route.max_attempts + 1):
                if not breaker.allow():
                    call.failed(target, "circuit_open")
                    break
                call.attempts += 1
                try:
                    # In the call's span, so the platform client's own spans are under it.
                    with use_span(self._spans[call.call_id], end_on_exit=False):
                        async with asyncio.timeout(timeout_s):
                            result = await attempt(target)
                except TimeoutError:
                    error = PlatformError(f"No response within {timeout_s}s", kind="timeout")
                except PlatformError as exc:
                    error = exc
                else:
                    breaker.record_success()
                    call.target = target
                    call.fallback_used = index > 0
                    return result

                call.failed(target, error.kind, error.status)
                last_error = error
                if not error.retryable:
                    # The platform answered, so it is up; this request or target cannot work.
                    breaker.record_success()
                    if error.kind == "invalid_request":
                        raise GatewayError(str(error), "invalid_request")
                    break  # e.g. bad key or unknown model: try the next target
                breaker.record_failure()
                if try_number == call.route.max_attempts:
                    break
                delay = self._retry.delay(try_number, error.retry_after_s)
                if delay is None:
                    break
                await self._sleep(delay)

        detail = f": {last_error}" if last_error else " (all circuits open)"
        raise GatewayError(
            f"All targets failed for route {call.route_name!r}{detail}", "unavailable"
        )

    async def _finish(self, record: CallRecord) -> None:
        """Ends the call's span with what the call did, counts it, and meters it."""
        _count(record)
        span = self._spans.pop(record.call_id, None)
        if span is not None:
            span.set_attributes(
                {
                    "model": record.model,
                    "platform": record.platform,
                    "outcome": record.outcome,
                    "attempts": record.attempts,
                    "fallback_used": record.fallback_used,
                    "tokens.input": record.usage.input_tokens,
                    "tokens.output": record.usage.output_tokens,
                    "tokens.cache_read": record.usage.cache_read_tokens,
                    "tokens.cache_write": record.usage.cache_write_5m_tokens
                    + record.usage.cache_write_1h_tokens,
                    "cost_usd": float(record.cost_usd),
                }
            )
            usage = record.usage
            span.set_attributes(
                {
                    "langfuse.observation.model.name": record.model,
                    "langfuse.observation.usage_details": json.dumps(
                        {
                            "input": usage.input_tokens,
                            "output": usage.output_tokens,
                            "cache_read_input_tokens": usage.cache_read_tokens,
                            "cache_creation_input_tokens": usage.cache_write_5m_tokens
                            + usage.cache_write_1h_tokens,
                        }
                    ),
                    "langfuse.observation.cost_details": json.dumps(
                        {"total": float(record.cost_usd)}
                    ),
                }
            )
            if record.ttft_ms is not None:
                span.set_attribute("ttft_ms", record.ttft_ms)
                first = record.started_at + record.ttft_ms / 1000
                span.set_attribute(
                    "langfuse.observation.completion_start_time",
                    datetime.fromtimestamp(first, UTC).isoformat(),
                )
            if record.outcome in ("error", "unavailable"):
                span.set_status(StatusCode.ERROR)
            span.end()
        await self._meter(record)

    def _payload(self, call: _Call, which: Literal["input", "output"], value: Any) -> None:
        """A generate call's request or completion on its span, for Langfuse, masked:
        prohibited data redacted (it was removed upstream; again here), emails, phone
        numbers, and the caller's names masked. Only when the span is exported."""
        span = self._spans.get(call.call_id)
        if span is not None and span.is_recording():
            masked = _masked_json(value, call.context.mask)
            span.set_attribute(f"langfuse.observation.{which}", masked)

    def _params(self, route: Route, target: Target, request: dict[str, Any]) -> dict[str, Any]:
        params = {"max_tokens": route.max_tokens, **request}
        if target.effort:
            params["output_config"] = {**params.get("output_config", {}), "effort": target.effort}
        return params

    def _record(
        self,
        call: _Call,
        *,
        outcome: Outcome,
        usage: Usage,
        ttft_ms: int | None,
        request_id: str | None,
    ) -> CallRecord:
        target = call.target or call.route.primary
        return CallRecord(
            call_id=call.call_id,
            context=call.context,
            route=call.route_name,
            platform=target.platform,
            model=target.model,
            outcome=outcome,
            attempts=call.attempts,
            fallback_used=call.fallback_used,
            fallback_path=call.fallback_path,
            usage=usage,
            cost_usd=cost_usd(self._config.pricing, target.model, usage),
            latency_ms=self._elapsed_ms(call),
            ttft_ms=ttft_ms,
            provider_request_id=request_id,
            started_at=call.started_at,
        )

    def _failure_record(self, call: _Call, error: GatewayError) -> CallRecord:
        outcome: Outcome = "unavailable" if error.kind == "unavailable" else "error"
        return self._record(call, outcome=outcome, usage=Usage(), ttft_ms=None, request_id=None)

    def _elapsed_ms(self, call: _Call) -> int:
        return round((self._clock() - call.started) * 1000)


class _StreamUsage:
    """Collects usage and the stop reason from stream events."""

    def __init__(self) -> None:
        self._usage: dict[str, Any] = {}
        self.stop_reason: str | None = None
        self._blocks: dict[int, dict[str, Any]] = {}  # the completion's text and tool calls

    def add(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "content_block_start":
            block = event.get("content_block") or {}
            if block.get("type") == "text":
                self._blocks[event["index"]] = {"type": "text", "text": block.get("text", "")}
            elif block.get("type") == "tool_use":
                tool = {"type": "tool_use", "name": block.get("name"), "input": ""}
                self._blocks[event["index"]] = tool
        elif kind == "content_block_delta" and event.get("index") in self._blocks:
            delta = event.get("delta") or {}
            block = self._blocks[event["index"]]
            if delta.get("type") == "text_delta":
                block["text"] += delta.get("text", "")
            elif delta.get("type") == "input_json_delta":
                block["input"] += delta.get("partial_json", "")
        if event.get("type") == "message_start":
            self._usage.update(event.get("message", {}).get("usage") or {})
        elif event.get("type") == "message_delta":
            # Counts in message_delta are cumulative; non-null values replace earlier ones.
            delta_usage = event.get("usage") or {}
            self._usage.update({k: v for k, v in delta_usage.items() if v is not None})
            self.stop_reason = (event.get("delta") or {}).get("stop_reason") or self.stop_reason

    def usage(self) -> Usage:
        return Usage.from_api(self._usage)

    def content(self) -> list[dict[str, Any]]:
        return [self._blocks[index] for index in sorted(self._blocks)]


_REPEATED = frozenset({"system", "tools"})  # the same on every call of a route


def _masked_json(value: Any, names: tuple[str, ...] = ()) -> str:
    """`value` as JSON, masked. A request's system prompt and tools, the same on every call
    and naming no one, are masked only the first time (masking whole requests was a tenth of
    the gateway's CPU); the rest, with the customer's words and the records, every time, with
    the caller's names, and never kept."""
    if not isinstance(value, dict):
        return _masked(_json(value), names)
    parts = (
        f"{json.dumps(key)}: "
        f"{_masked_once(_json(part)) if key in _REPEATED else _masked(_json(part), names)}"
        for key, part in value.items()
    )
    return "{" + ", ".join(parts) + "}"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _masked(text: str, names: tuple[str, ...] = ()) -> str:
    return mask(redact(text).text, names)


_masked_once = functools.lru_cache(maxsize=32)(_masked)


def _outcome(stop_reason: str | None) -> Outcome:
    if stop_reason == "refusal":
        return "refused"
    if stop_reason == "max_tokens":
        return "max_tokens"
    return "ok"


def _count(record: CallRecord) -> None:
    """The call in the llm.* metrics."""
    labels = {"tenant": record.context.tenant_id, "route": record.route, "model": record.model}
    _CALLS.add(
        1,
        {
            **labels,
            "platform": record.platform,
            "outcome": record.outcome,
            "fallback_used": record.fallback_used,
        },
    )
    usage = record.usage
    for kind, tokens in (
        ("input", usage.input_tokens),
        ("output", usage.output_tokens),
        ("cache_read", usage.cache_read_tokens),
        ("cache_write", usage.cache_write_5m_tokens + usage.cache_write_1h_tokens),
    ):
        if tokens:
            _TOKENS.add(tokens, {**labels, "kind": kind})
    if record.cost_usd:
        _COST.add(float(record.cost_usd), labels)
    _DURATION.record(record.latency_ms, {**labels, "outcome": record.outcome})
    if record.ttft_ms is not None:
        _TTFT.record(record.ttft_ms, labels)
