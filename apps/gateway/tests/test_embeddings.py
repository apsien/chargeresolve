"""The embedding cache: hits skip the platform, misses are embedded and stored, and a
broken cache never fails the call."""

import logging
from collections.abc import AsyncIterator

import pytest
import redis.asyncio as redis
from gateway_fakes import make_harness

from chargeresolve_gateway.embeddings import CachedEmbedder, RedisEmbeddingCache, cache_key
from chargeresolve_gateway.executor import CallContext

pytestmark = pytest.mark.anyio

CONTEXT = CallContext(tenant_id="larkfield-outdoor")


class DictCache:
    def __init__(self) -> None:
        self.items: dict[str, list[float]] = {}

    async def get_many(self, keys: list[str]) -> list[list[float] | None]:
        return [self.items.get(key) for key in keys]

    async def set_many(self, items: dict[str, list[float]]) -> None:
        self.items.update(items)


async def test_only_misses_are_embedded() -> None:
    harness = make_harness({})
    embedder = CachedEmbedder(harness.executor, DictCache())
    await embedder.embed("embed", ["tent"], "document", CONTEXT)

    result = await embedder.embed("embed", ["boots", "tent"], "document", CONTEXT)

    assert harness.retrieval.calls[-1] == ("embed-a", ["boots"])
    assert result.cache_hits == 1
    assert result.vectors == [[5.0, 6.0, 7.0, 8.0], [4.0, 5.0, 6.0, 7.0]]
    assert result.record is not None


async def test_all_cached_makes_no_call_and_no_metering() -> None:
    harness = make_harness({})
    embedder = CachedEmbedder(harness.executor, DictCache())
    await embedder.embed("embed", ["tent"], "document", CONTEXT)

    result = await embedder.embed("embed", ["tent"], "document", CONTEXT)

    assert (result.cache_hits, result.record) == (1, None)
    assert len(harness.retrieval.calls) == 1
    assert len(harness.metered) == 1


def test_key_depends_on_model_dimensions_and_input_type() -> None:
    keys = {
        cache_key("voyage", "voyage-4", 1024, "query", "tent"),
        cache_key("voyage", "voyage-4", 512, "query", "tent"),
        cache_key("voyage", "voyage-4", 1024, "document", "tent"),
        cache_key("voyage", "voyage-4-lite", 1024, "query", "tent"),
    }
    assert len(keys) == 4


@pytest.fixture
async def redis_client() -> AsyncIterator[redis.Redis]:
    client = redis.Redis.from_url("redis://localhost:6379/15")
    try:
        await client.ping()
    except redis.ConnectionError:
        await client.aclose()
        pytest.skip("Redis is not running; start it with `make up`")
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


async def test_redis_round_trip(redis_client: redis.Redis) -> None:
    cache = RedisEmbeddingCache(redis_client)

    await cache.set_many({"a": [0.5, -1.25, 3.0]})

    assert await cache.get_many(["a", "b"]) == [[0.5, -1.25, 3.0], None]
    assert 0 < await redis_client.ttl("a") <= 30 * 24 * 3600


async def test_unreachable_redis_is_a_miss(caplog: pytest.LogCaptureFixture) -> None:
    client = redis.Redis.from_url("redis://localhost:1/0", socket_connect_timeout=0.2)
    harness = make_harness({})
    embedder = CachedEmbedder(harness.executor, RedisEmbeddingCache(client))

    with caplog.at_level(logging.ERROR):
        result = await embedder.embed("embed", ["tent"], "query", CONTEXT)
    await client.aclose()

    assert result.vectors == [[4.0, 5.0, 6.0, 7.0]]
    assert "Embedding cache read failed" in caplog.text
    assert "Embedding cache write failed" in caplog.text
