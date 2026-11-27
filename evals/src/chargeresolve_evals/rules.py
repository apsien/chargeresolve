"""The retrieval eval over the networks' rules (make rules-eval): for each question in
evals/datasets/rules.yaml, the top 5 sections by words alone, by meaning alone, both merged,
and both merged then reranked. Reports recall@5 (the share of a question's expected sections
in its top 5, averaged) and MRR (one over the rank of the first expected section, averaged).
Needs the rules ingested (make rules) and the gateway running; Voyage calls, well under a
cent.
"""

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import get_args

import httpx2
import yaml
from sqlalchemy.ext.asyncio import create_async_engine

from chargeresolve_agents.retrieval import SYSTEM_TENANT, Gateway, Mode, RulesSearch
from chargeresolve_agents.settings import Settings

QUESTIONS = Path(__file__).parents[2] / "datasets" / "rules.yaml"
K = 5


@dataclass(frozen=True)
class Question:
    q: str
    expected: list[str]


def load_questions(path: Path = QUESTIONS) -> list[Question]:
    return [Question(**item) for item in yaml.safe_load(path.read_text())["questions"]]


def scores(found: list[list[str]], questions: list[Question]) -> tuple[float, float]:
    """recall@K and MRR, given each question's top ids."""
    recall = mrr = 0.0
    for ids, question in zip(found, questions, strict=True):
        top = ids[:K]
        recall += sum(1 for e in question.expected if e in top) / len(question.expected)
        ranks = [rank for rank, i in enumerate(top, start=1) if i in question.expected]
        mrr += 1 / ranks[0] if ranks else 0.0
    return recall / len(questions), mrr / len(questions)


async def run() -> None:
    settings = Settings()
    if settings.gateway_api_key is None:
        raise SystemExit("GATEWAY_API_KEY is not set: add it to .env (see .env.example)")
    questions = load_questions()
    engine = create_async_engine(settings.database_url)
    headers = {"Authorization": f"Bearer {settings.gateway_api_key.get_secret_value()}"}
    async with httpx2.AsyncClient(
        base_url=settings.gateway_url, headers=headers, timeout=60
    ) as http:
        search = RulesSearch(engine, Gateway(http, SYSTEM_TENANT))
        print(f"{len(questions)} questions, top {K}")
        print(f"{'search':<10} {'recall@5':>9} {'MRR':>6}")
        for mode in get_args(Mode):
            found = [[p["id"] for p in await search.search(q.q, K, mode)] for q in questions]
            recall, mrr = scores(found, questions)
            print(f"{mode:<10} {recall:>9.2f} {mrr:>6.2f}")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
