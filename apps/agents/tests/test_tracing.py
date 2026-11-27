"""A round's trace as Langfuse gets it: only the spans marked as observations (the
collector's filter), one tree per round, carrying ids and counts, never payloads."""

from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest
from agents_fakes import DISPUTE_ID, Processor, Script, store
from alembic import command
from alembic.config import Config
from langgraph.checkpoint.memory import InMemorySaver
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from chargeresolve_agents.rounds import Rounds

pytestmark = pytest.mark.anyio
ALEMBIC_INI = Path(__file__).parents[3] / "libs" / "db" / "alembic.ini"
MERCHANT = "larkfield-outdoor"
OBSERVATION = "langfuse.observation.type"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("chargeresolve_tracing_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO merchants (id, name) VALUES ('larkfield-outdoor', 'L')"))
    engine.dispose()
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM decisions"))
        await conn.execute(text("DELETE FROM dispute_runs"))
    yield engine
    await engine.dispose()


def _kept(spans: InMemorySpanExporter) -> dict[int, ReadableSpan]:
    return {
        s.context.span_id: s
        for s in spans.get_finished_spans()
        if s.attributes and s.attributes.get(OBSERVATION)
    }


def _parent(span: ReadableSpan, kept: dict[int, ReadableSpan]) -> Any:
    return kept.get(span.parent.span_id) if span.parent else None


async def test_a_round_is_one_tree_of_agents_and_tools(
    engine: AsyncEngine, spans: InMemorySpanExporter
) -> None:
    processor = Processor()
    script = Script()
    rounds = Rounds(engine, script.systems(store(), processor.server), InMemorySaver(), MERCHANT)
    view = await rounds.start_round(DISPUTE_ID)
    await rounds.resume_round(view.thread_id, "approve", by="analyst")

    kept = _kept(spans)
    by_name = {s.name: s for s in kept.values()}
    root = by_name["round"]
    assert {s.context.trace_id for s in kept.values()} == {root.context.trace_id}
    # Every kept span hangs from a kept span: nothing is orphaned by the filter.
    assert [s.name for s in kept.values() if s.parent and _parent(s, kept) is None] == []
    children = sorted(s.name for s in kept.values() if _parent(s, kept) is root)
    assert children == [
        "assess",
        "conversations",
        "decision",
        "history",
        "network_rules",
        "order",
        "reviewer",
        "shipping",
        "supervisor",
        "writer",
    ]
    # get_dispute: by the supervisor, and by submit to look for this round's submission.
    parents = {_parent(x, kept).name for x in kept.values() if x.name == "get_dispute"}
    assert parents == {"supervisor", "submit"}
    assert root.attributes is not None
    assert root.attributes["langfuse.session.id"] == f"{MERCHANT}:{DISPUTE_ID}"
    assert _parent(by_name["get_tracking"], kept) is by_name["shipping"]
    assert _parent(by_name["get_proof_of_delivery"], kept) is by_name["shipping"]
    assert _parent(by_name["get_conversation"], kept) is by_name["conversations"]
    assert _parent(by_name["get_charge"], kept) is by_name["history"]
    # The decision, in what would be another process, continues the round's trace.
    assert _parent(by_name["decision"], kept) is root
    assert _parent(by_name["submit_evidence"], kept) is by_name["submit"]
    assert _parent(by_name["submit"], kept) is by_name["decision"]


async def test_the_graphs_spans_carry_ids_and_counts_never_payloads(
    engine: AsyncEngine, spans: InMemorySpanExporter
) -> None:
    processor = Processor()
    script = Script()
    rounds = Rounds(engine, script.systems(store(), processor.server), InMemorySaver(), MERCHANT)
    view = await rounds.start_round(DISPUTE_ID)
    await rounds.resume_round(view.thread_id, "approve", by="analyst")

    kept = list(_kept(spans).values())
    attributes = [dict(s.attributes or {}) for s in kept]
    assert not [a for a in attributes for key in a if key.startswith("langfuse.observation.input")]
    assert not [a for a in attributes for key in a if key.startswith("langfuse.observation.output")]
    shipping = next(s for s in kept if s.name == "shipping")
    assert shipping.attributes is not None
    assert shipping.attributes["evidence.count"] == 2
    sources = list(shipping.attributes["evidence.sources"])  # type: ignore[arg-type]
    assert sources == ["pod:LO-100123-F1", "tracking:LO-100123-F1:6"]
    texts = " ".join(str(v) for a in attributes for v in a.values())
    assert "Delivered to Denver" not in texts  # a finding
    assert "1ZABC, delivered." not in texts  # the draft
