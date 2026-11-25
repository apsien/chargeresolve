"""Test helpers for the gateway: scriptable fake platforms and a small route config.

The fake platforms play back scripted results per model, so retries, timeouts, fallbacks,
and stream failures can be tested without calling a real model.
"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from chargeresolve_gateway.config import (
    Budgets,
    GatewayConfig,
    ModelPrice,
    Pricing,
    Route,
    Target,
    TenantSettings,
)
from chargeresolve_gateway.executor import CallRecord, Executor
from chargeresolve_gateway.limits import BudgetGuard, RateLimiter
from chargeresolve_gateway.platforms.base import (
    Completion,
    Embeddings,
    InputType,
    OpenStream,
    PlatformError,
    Ranking,
)

HANG = "hang"  # script item: never respond (exercises timeouts)


def message(
    text: str = "Hello",
    stop_reason: str = "end_turn",
    input_tokens: int = 100,
    output_tokens: int = 20,
) -> dict[str, Any]:
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "stop_reason": stop_reason,
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }


def stream_events(
    text: str = "Hello",
    stop_reason: str = "end_turn",
    input_tokens: int = 100,
    output_tokens: int = 20,
) -> list[Any]:
    return [
        {"type": "message_start", "message": {"usage": {"input_tokens": input_tokens}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason},
            "usage": {"output_tokens": output_tokens},
        },
        {"type": "message_stop"},
    ]


def overloaded() -> PlatformError:
    return PlatformError("Overloaded", kind="overloaded", status=529)


@dataclass
class FakePlatform:
    """Pops the next scripted item for the model on each call.

    create: a message dict is returned, a PlatformError raised, HANG never answers.
    stream: a list of events is streamed (a PlatformError or HANG inside the list fails or
    stalls at that point); a PlatformError or HANG instead of a list fails or stalls on open.
    """

    script: dict[str, list[Any]] = field(default_factory=dict)
    name: str = "anthropic"
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    closed_streams: int = 0

    def _next(self, model: str, params: dict[str, Any]) -> Any:
        self.calls.append((model, params))
        return self.script[model].pop(0)

    async def create(self, model: str, params: dict[str, Any]) -> Completion:
        item = self._next(model, params)
        if isinstance(item, PlatformError):
            raise item
        if item == HANG:
            await asyncio.sleep(3600)
        return Completion(message=item, request_id=f"req_{model}")

    async def stream(self, model: str, params: dict[str, Any]) -> OpenStream:
        item = self._next(model, params)
        if isinstance(item, PlatformError):
            raise item
        if item == HANG:
            await asyncio.sleep(3600)

        async def events() -> AsyncIterator[dict[str, Any]]:
            for event in item:
                if isinstance(event, PlatformError):
                    raise event
                if event == HANG:
                    await asyncio.sleep(3600)
                yield event

        async def close() -> None:
            self.closed_streams += 1

        return OpenStream(events=events(), close=close, request_id=f"req_{model}")


def vector(text: str, dimensions: int = 4) -> list[float]:
    """A made-up embedding that differs per text."""
    return [float(len(text) + i) for i in range(dimensions)]


@dataclass
class FakeRetrievalPlatform:
    """Embeds with `vector()` and ranks documents by length, longest first, unless the next
    scripted item for the model is a PlatformError or HANG."""

    script: dict[str, list[Any]] = field(default_factory=dict)
    name: str = "voyage"
    calls: list[tuple[str, list[str]]] = field(default_factory=list)

    async def _scripted(self, model: str) -> None:
        if self.script.get(model):
            item = self.script[model].pop(0)
            if isinstance(item, PlatformError):
                raise item
            if item == HANG:
                await asyncio.sleep(3600)

    async def embed(
        self, model: str, texts: list[str], *, input_type: InputType, dimensions: int
    ) -> Embeddings:
        self.calls.append((model, texts))
        await self._scripted(model)
        return Embeddings(
            vectors=[vector(text, dimensions) for text in texts],
            total_tokens=sum(len(text.split()) for text in texts),
            request_id=f"req_{model}",
        )

    async def rerank(
        self, model: str, query: str, documents: list[str], *, top_k: int | None
    ) -> Ranking:
        self.calls.append((model, documents))
        await self._scripted(model)
        order = sorted(range(len(documents)), key=lambda i: -len(documents[i]))
        results = [(i, round(1 - rank / len(documents), 3)) for rank, i in enumerate(order)]
        return Ranking(
            results=results[:top_k] if top_k else results,
            total_tokens=len(query.split()) + sum(len(d.split()) for d in documents),
            request_id=f"req_{model}",
        )


def make_config(**route_overrides: Any) -> GatewayConfig:
    route = {
        "primary": Target(platform="anthropic", model="model-a", effort="low"),
        "fallbacks": [Target(platform="anthropic", model="model-b")],
        "timeout_s": 1.0,
        "ttft_timeout_s": 0.2,
        "max_tokens": 256,
        "max_attempts": 2,
    } | route_overrides
    price = ModelPrice(input=Decimal(1), output=Decimal(2), cache_read=Decimal("0.1"))
    return GatewayConfig(
        routes={
            "test": Route(**route),
            "embed": Route(
                kind="embed",
                primary=Target(platform="voyage", model="embed-a"),
                dimensions=4,
                timeout_s=1.0,
            ),
            "rerank": Route(
                kind="rerank", primary=Target(platform="voyage", model="rerank-a"), timeout_s=1.0
            ),
        },
        pricing=Pricing(
            cache_write_multipliers={"5m": Decimal("1.25"), "1h": Decimal(2)},
            models={
                "model-a": price,
                "model-b": price,
                "embed-a": ModelPrice(input=Decimal(1)),
                "rerank-a": ModelPrice(input=Decimal(1)),
            },
        ),
    )


@dataclass
class Harness:
    platform: FakePlatform
    retrieval: FakeRetrievalPlatform
    executor: Executor
    metered: list[CallRecord]
    sleeps: list[float]


TENANTS = {"larkfield-outdoor": TenantSettings(budgets=Budgets())}


def make_harness(
    script: dict[str, list[Any]],
    tenants: dict[str, TenantSettings] = TENANTS,
    budgets: BudgetGuard | None = None,
    rate_limiter: RateLimiter | None = None,
    bedrock: FakePlatform | None = None,
    **route_overrides: Any,
) -> Harness:
    """`script` covers both platforms, keyed by model. Calls can be for the tenants in
    `tenants`; budgets and rate limits are checked only when given; `bedrock`, when given,
    serves the routes' Bedrock targets."""
    platform = FakePlatform(script=script)
    retrieval = FakeRetrievalPlatform(script=script)
    metered: list[CallRecord] = []
    sleeps: list[float] = []

    async def meter(record: CallRecord) -> None:
        metered.append(record)

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    platforms: dict[str, FakePlatform] = {"anthropic": platform}
    if bedrock is not None:
        platforms["bedrock"] = bedrock
    executor = Executor(
        make_config(**route_overrides),
        platforms,
        meter,
        tenants=tenants,
        budgets=budgets,
        rate_limiter=rate_limiter,
        retrieval_platforms={"voyage": retrieval},
        sleep=sleep,
    )
    return Harness(platform, retrieval, executor, metered, sleeps)
