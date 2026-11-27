"""Retrieval over the networks' rules (config/rules/networks/*.md): which evidence answers
each reason code, and which fields carry it. The writer is given the top passages.

Ingest (`make rules`): each document is cut at its `##` headings; each section is embedded
through the gateway (route rules_embed, billed to the system tenant `chargeresolve`) and
stored in rule_chunks, with its words indexed for full-text search.

Search: by meaning (pgvector, cosine distance) and by words (Postgres full-text, any word),
merged by reciprocal rank fusion, then reranked through the gateway (rules_rerank). If the
query can't be embedded, the words alone are used; if the reranker fails, the merged order.

uv run python -m chargeresolve_agents.retrieval     ingests the rules (make rules)
"""

import asyncio
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx2
from pgvector.sqlalchemy import Vector
from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

logger = logging.getLogger(__name__)

Json = dict[str, Any]
Mode = Literal["words", "meaning", "merged", "reranked"]
SYSTEM_TENANT = "chargeresolve"
EMBED_ROUTE, RERANK_ROUTE = "rules_embed", "rules_rerank"
CANDIDATES = 20  # from each search, before merging
RRF_K = 60
EMBEDDING = Vector(1024)  # voyage-4 at 1024 dimensions; the column is vector(1024)


@dataclass(frozen=True)
class Chunk:
    id: str  # <document>#<heading's slug>
    document: str
    heading: str
    text: str


def chunks(corpus: Path) -> list[Chunk]:
    """Every document's sections: the text before the first `##` is the overview."""
    found = []
    for path in sorted(corpus.glob("*.md")):
        heading, lines = "Overview", list[str]()
        sections: list[tuple[str, list[str]]] = []
        for line in path.read_text().splitlines():
            if line.startswith("## "):
                sections.append((heading, lines))
                heading, lines = line[3:].strip(), []
            elif not line.startswith("# "):
                lines.append(line)
        sections.append((heading, lines))
        for heading, body in sections:
            content = "\n".join(body).strip()
            if content:
                found.append(Chunk(f"{path.stem}#{_slug(heading)}", path.stem, heading, content))
    return found


class Gateway:
    """The gateway's embed and rerank routes, for one tenant."""

    def __init__(self, http: httpx2.AsyncClient, tenant_id: str):
        self._http, self._tenant_id = http, tenant_id

    async def embed(self, texts: list[str], input_type: str) -> list[list[float]]:
        body = {
            "route": EMBED_ROUTE,
            "tenant_id": self._tenant_id,
            "input_type": input_type,
            "texts": texts,
        }
        response = await self._http.post("/v1/embed", json=body)
        response.raise_for_status()
        vectors: list[list[float]] = response.json()["embeddings"]
        return vectors

    async def rerank(self, query: str, documents: list[str]) -> list[int]:
        """The documents' indexes, most relevant first."""
        body = {
            "route": RERANK_ROUTE,
            "tenant_id": self._tenant_id,
            "query": query,
            "documents": documents,
        }
        response = await self._http.post("/v1/rerank", json=body)
        response.raise_for_status()
        return [r["index"] for r in response.json()["results"]]


async def ingest(engine: AsyncEngine, gateway: Gateway, found: Sequence[Chunk]) -> int:
    """Replaces rule_chunks with these chunks and their embeddings."""
    vectors = await gateway.embed([f"{c.heading}\n{c.text}" for c in found], "document")
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM rule_chunks"))
        for chunk, vector in zip(found, vectors, strict=True):
            await conn.execute(
                text(
                    "INSERT INTO rule_chunks (id, document, heading, text, embedding) "
                    "VALUES (:id, :document, :heading, :text, :embedding)"
                ).bindparams(bindparam("embedding", type_=EMBEDDING)),
                {
                    "id": chunk.id,
                    "document": chunk.document,
                    "heading": chunk.heading,
                    "text": chunk.text,
                    "embedding": vector,
                },
            )
    return len(found)


class RulesSearch:
    def __init__(self, engine: AsyncEngine, gateway: Gateway):
        self._engine, self._gateway = engine, gateway

    async def search(self, query: str, k: int = 5, mode: Mode = "reranked") -> list[Json]:
        """The top k passages: {id, document, heading, text}."""
        by_words = await self._by_words(query) if mode != "meaning" else []
        by_meaning: list[Json] = []
        if mode != "words":
            try:
                by_meaning = await self._by_meaning(query)
            except Exception as exc:
                if mode == "meaning":
                    raise
                logger.warning("Embedding the query failed (%s): searching by words alone", exc)
        if mode == "words":
            return by_words[:k]
        if mode == "meaning":
            return by_meaning[:k]
        merged = _fused([by_meaning, by_words])
        if mode == "merged" or not merged:
            return merged[:k]
        try:
            order = await self._gateway.rerank(
                query, [f"{p['heading']}\n{p['text']}" for p in merged]
            )
        except Exception as exc:
            logger.warning("Reranking failed (%s): the merged order is kept", exc)
            return merged[:k]
        return [merged[i] for i in order][:k]

    async def _by_words(self, query: str) -> list[Json]:
        words = sorted(set(re.findall(r"[a-z]+", query.lower())))
        if not words:
            return []
        statement = text(
            "SELECT id, document, heading, text FROM rule_chunks, "
            "to_tsquery('english', :query) AS q WHERE words @@ q "
            "ORDER BY ts_rank(words, q) DESC, id LIMIT :n"
        )
        async with self._engine.connect() as conn:
            rows = await conn.execute(statement, {"query": " | ".join(words), "n": CANDIDATES})
            return [dict(row._mapping) for row in rows]

    async def _by_meaning(self, query: str) -> list[Json]:
        [vector] = await self._gateway.embed([query], "query")
        statement = text(
            "SELECT id, document, heading, text FROM rule_chunks "
            "ORDER BY embedding <=> :vector, id LIMIT :n"
        ).bindparams(bindparam("vector", type_=EMBEDDING))
        async with self._engine.connect() as conn:
            rows = await conn.execute(statement, {"vector": vector, "n": CANDIDATES})
            return [dict(row._mapping) for row in rows]


def _fused(rankings: Sequence[Sequence[Json]]) -> list[Json]:
    """Reciprocal rank fusion: each passage scores 1/(60 + rank) in each list it is in."""
    scores: dict[str, float] = {}
    passages: dict[str, Json] = {}
    for ranking in rankings:
        for rank, passage in enumerate(ranking, start=1):
            scores[passage["id"]] = scores.get(passage["id"], 0.0) + 1 / (RRF_K + rank)
            passages[passage["id"]] = passage
    return [passages[i] for i in sorted(scores, key=lambda i: (-scores[i], i))]


def _slug(heading: str) -> str:
    return "-".join(re.findall(r"[a-z0-9]+", heading.lower()))


async def _ingest_all() -> None:
    from chargeresolve_agents.settings import Settings

    settings = Settings()
    if settings.gateway_api_key is None:
        raise SystemExit("GATEWAY_API_KEY is not set: add it to .env (see .env.example)")
    found = chunks(settings.rules_dir / "networks")
    engine = create_async_engine(settings.database_url)
    headers = {"Authorization": f"Bearer {settings.gateway_api_key.get_secret_value()}"}
    async with httpx2.AsyncClient(
        base_url=settings.gateway_url, headers=headers, timeout=60
    ) as http:
        count = await ingest(engine, Gateway(http, SYSTEM_TENANT), found)
    await engine.dispose()
    documents = len({c.document for c in found})
    print(f"Rules: {count} sections of {documents} documents embedded into rule_chunks")


if __name__ == "__main__":
    asyncio.run(_ingest_all())
