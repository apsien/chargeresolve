"""Embedding with a cache in front.

Texts already embedded with the same model, dimension, and input type are served from the
cache; only the rest are sent to the platform. A cache failure is logged and treated as a
miss: the cache must never fail an embedding call.
"""

import hashlib
import logging
from array import array
from dataclasses import dataclass
from typing import Protocol, cast

import redis.asyncio as redis

from chargeresolve_gateway.executor import CallContext, CallRecord, Executor
from chargeresolve_gateway.platforms.base import InputType

logger = logging.getLogger(__name__)

TTL_S = 30 * 24 * 3600


class EmbeddingCache(Protocol):
    async def get_many(self, keys: list[str]) -> list[list[float] | None]: ...

    async def set_many(self, items: dict[str, list[float]]) -> None: ...


class RedisEmbeddingCache:
    """Vectors stored as float32 bytes (4 KB for 1024 dimensions), expiring after 30 days."""

    def __init__(self, client: redis.Redis):
        self._client = client

    async def get_many(self, keys: list[str]) -> list[list[float] | None]:
        try:
            # The client returns bytes (decode_responses is off).
            values = cast(list[bytes | None], await self._client.mget(keys))
        except redis.RedisError:
            logger.exception("Embedding cache read failed")
            return [None] * len(keys)
        return [_unpack(value) if value is not None else None for value in values]

    async def set_many(self, items: dict[str, list[float]]) -> None:
        try:
            async with self._client.pipeline(transaction=False) as pipe:
                for key, vector in items.items():
                    pipe.set(key, array("f", vector).tobytes(), ex=TTL_S)
                await pipe.execute()
        except redis.RedisError:
            logger.exception("Embedding cache write failed")


class NoCache:
    async def get_many(self, keys: list[str]) -> list[list[float] | None]:
        return [None] * len(keys)

    async def set_many(self, items: dict[str, list[float]]) -> None:
        pass


@dataclass(frozen=True)
class EmbedResult:
    vectors: list[list[float]]
    model: str
    cache_hits: int
    record: CallRecord | None  # None when every text was cached and no call was made


class CachedEmbedder:
    def __init__(self, executor: Executor, cache: EmbeddingCache):
        self._executor = executor
        self._cache = cache

    async def embed(
        self, route_name: str, texts: list[str], input_type: InputType, context: CallContext
    ) -> EmbedResult:
        route = self._executor.route(route_name, "embed", context.tenant_id)
        target = route.primary  # embed routes have no fallbacks
        keys = [
            cache_key(target.platform, target.model, route.dimensions, input_type, text)
            for text in texts
        ]
        cached = await self._cache.get_many(keys)
        missing = [i for i, vector in enumerate(cached) if vector is None]
        if not missing:
            return EmbedResult(
                vectors=_complete(cached), model=target.model, cache_hits=len(texts), record=None
            )

        result = await self._executor.embed(
            route_name, [texts[i] for i in missing], input_type, context
        )
        for i, vector in zip(missing, result.vectors, strict=True):
            cached[i] = vector
        await self._cache.set_many(
            {keys[i]: vector for i, vector in zip(missing, result.vectors, strict=True)}
        )
        return EmbedResult(
            vectors=_complete(cached),
            model=target.model,
            cache_hits=len(texts) - len(missing),
            record=result.record,
        )


def cache_key(
    platform: str, model: str, dimensions: int | None, input_type: InputType, text: str
) -> str:
    digest = hashlib.sha256(
        "\0".join([platform, model, str(dimensions), input_type, text]).encode()
    ).hexdigest()
    return f"emb:v1:{digest}"


def _unpack(value: bytes) -> list[float]:
    vector = array("f")
    vector.frombytes(value)
    return vector.tolist()


def _complete(vectors: list[list[float] | None]) -> list[list[float]]:
    return [vector for vector in vectors if vector is not None]
