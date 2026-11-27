"""Retrieval over the networks' rules: the corpus cut into sections, ingested with their
embeddings, and searched by words, by meaning, merged, and reranked, with the fallbacks when
the gateway fails. The gateway is a fake (embeddings from the words' hashes); the database
is a throwaway one with pgvector."""

import hashlib
import math
import re
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from chargeresolve_agents.retrieval import Gateway, RulesSearch, _fused, chunks, ingest

pytestmark = pytest.mark.anyio
ALEMBIC_INI = Path(__file__).parents[3] / "libs" / "db" / "alembic.ini"
CORPUS = Path(__file__).parents[3] / "config" / "rules" / "networks"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class FakeGateway(Gateway):
    """Embeddings from the words' hashes, so texts sharing words are near; the reranker
    puts the documents naming the query's first word first."""

    def __init__(self, embed_fails: bool = False, rerank_fails: bool = False):
        self.embed_fails, self.rerank_fails = embed_fails, rerank_fails
        self.reranked = 0

    async def embed(self, texts: list[str], input_type: str) -> list[list[float]]:
        if self.embed_fails:
            raise RuntimeError("voyage is down")
        return [_vector(t) for t in texts]

    async def rerank(self, query: str, documents: list[str]) -> list[int]:
        if self.rerank_fails:
            raise RuntimeError("voyage is down")
        self.reranked += 1
        first = query.split()[0].lower()
        return sorted(range(len(documents)), key=lambda i: first not in documents[i].lower())


def _vector(text: str) -> list[float]:
    vector = [0.0] * 1024
    for word in re.findall(r"[a-z]+", text.lower()):
        vector[int(hashlib.sha256(word.encode()).hexdigest(), 16) % 1024] += 1.0
    norm = math.sqrt(sum(v * v for v in vector)) or 1.0
    return [v / norm for v in vector]


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("chargeresolve_retrieval_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    await ingest(engine, FakeGateway(), chunks(CORPUS))
    yield engine
    await engine.dispose()


def test_the_corpus_is_cut_at_its_headings() -> None:
    found = chunks(CORPUS)

    assert {c.document for c in found} == {
        "product_not_received",
        "credit_not_processed",
        "product_unacceptable",
        "fraudulent",
        "duplicate",
    }
    ids = [c.id for c in found]
    assert len(ids) == len(set(ids))
    signed = next(
        c for c in found if c.id == "product_not_received#proof-of-delivery-and-signatures"
    )
    assert signed.heading == "Proof of delivery and signatures"
    assert signed.text.startswith("When the carrier holds a proof of delivery")
    assert all(not c.text.startswith("#") for c in found)


def test_rank_fusion_favours_what_both_searches_found() -> None:
    a, b, c = {"id": "a"}, {"id": "b"}, {"id": "c"}

    assert [p["id"] for p in _fused([[a, b], [b, c]])] == ["b", "a", "c"]


async def test_ingest_replaces_the_chunks(engine: AsyncEngine) -> None:
    count = await ingest(engine, FakeGateway(), chunks(CORPUS)[:3])

    search = RulesSearch(engine, FakeGateway())
    assert count == 3
    assert len(await search.search("dispute", k=10, mode="words")) <= 3


async def test_each_way_of_searching_finds_the_section(engine: AsyncEngine) -> None:
    gateway = FakeGateway()
    search = RulesSearch(engine, gateway)
    query = "signed proof of delivery signature"
    expected = "product_not_received#proof-of-delivery-and-signatures"

    for mode in ("words", "meaning", "merged", "reranked"):
        found = await search.search(query, k=5, mode=mode)  # type: ignore[arg-type]
        assert expected in [p["id"] for p in found], mode
        assert len(found) <= 5
    assert gateway.reranked == 1


async def test_without_embeddings_the_words_alone_are_used(engine: AsyncEngine) -> None:
    search = RulesSearch(engine, FakeGateway(embed_fails=True))

    found = await search.search("duplicate charge separate orders", k=3)

    assert found and all(p["document"] == "duplicate" for p in found[:2])


async def test_without_the_reranker_the_merged_order_is_kept(engine: AsyncEngine) -> None:
    gateway = FakeGateway(rerank_fails=True)
    search = RulesSearch(engine, gateway)

    reranked = await search.search("refund policy disclosure checkout", k=5)
    merged = await search.search("refund policy disclosure checkout", k=5, mode="merged")

    assert reranked == merged
