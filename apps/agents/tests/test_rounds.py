"""A round through the graph with scripted models and fake tools: the evidence agents in
parallel, the checks in code, the reviewer's limit, approval, one submission per round,
and a fresh run after a drop. The runs are recorded in a throwaway database."""

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from agents_fakes import DISPUTE_ID, ORDER_ID, TRACKING, Processor, Script, store
from alembic import command
from alembic.config import Config
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from chargeresolve_agents import graph
from chargeresolve_agents.rounds import RoundRefused, Rounds

pytestmark = pytest.mark.anyio
ALEMBIC_INI = Path(__file__).parents[3] / "libs" / "db" / "alembic.ini"
MERCHANT = "larkfield-outdoor"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("chargeresolve_agents_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO merchants (id, name) VALUES (:m, 'Larkfield Outdoor')"),
            {"m": MERCHANT},
        )
    engine.dispose()
    return url


@pytest.fixture
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_url)
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM dispute_runs"))
    yield engine
    await engine.dispose()


@dataclass
class World:
    rounds: Rounds
    script: Script
    processor: Processor
    store: object


def _world(engine: AsyncEngine, script: Script | None = None) -> World:
    script = script or Script()
    processor = Processor()
    store_ = store()
    systems = script.systems(store_, processor.server)
    rounds = Rounds(engine, graph.build(systems, InMemorySaver()), processor.server, MERCHANT)
    return World(rounds, script, processor, store_)


async def test_a_round_runs_to_approval_with_evidence_from_three_agents_at_once(
    engine: AsyncEngine,
) -> None:
    w = _world(engine)  # the script's barrier fails unless the three agents run together

    view = await w.rounds.start_round(DISPUTE_ID)

    assert (view.thread_id, view.status) == (f"{DISPUTE_ID}:1", "awaiting_approval")
    assert sorted(i["agent"] for i in view.state["evidence"]) == ["history", "order", "shipping"]
    assert view.state["draft"]["shipping_tracking_number"]["sources"] == [TRACKING]
    assert view.state["review"] == {"ok": True, "fixes": [], "by": "model"}
    assert w.processor.submissions == {}
    assert await w.rounds.awaiting(DISPUTE_ID) == f"{DISPUTE_ID}:1"


async def test_evidence_counts_only_if_a_tool_returned_its_source(engine: AsyncEngine) -> None:
    w = _world(engine)

    view = await w.rounds.start_round(DISPUTE_ID)

    sources = {i["source"] for i in view.state["evidence"]}
    assert "refund:LO-999-R1" not in sources
    assert [d["source"] for d in view.state["dropped"]] == ["refund:LO-999-R1"]


async def test_the_supervisor_chooses_the_agents(engine: AsyncEngine) -> None:
    w = _world(engine, Script(agents=["order", "shipping"], parallel=2))

    view = await w.rounds.start_round(DISPUTE_ID)

    assert {i["agent"] for i in view.state["evidence"]} == {"order", "shipping"}
    assert w.processor.server.called("get_charge") == []


async def test_an_unknown_citation_fails_in_code_and_the_writer_is_sent_back_twice(
    engine: AsyncEngine,
) -> None:
    bad = [{"field": "uncategorized_text", "text": "Refunded.", "sources": ["refund:LO-1-R9"]}]
    w = _world(engine, Script(draft=bad))

    view = await w.rounds.start_round(DISPUTE_ID)

    assert w.script.calls["writer"] == 3
    assert "reviewer" not in w.script.calls  # the check in code needs no model
    assert view.state["review"]["by"] == "code"
    assert view.state["review"]["fixes"] == [
        "uncategorized_text: refund:LO-1-R9 is not a source in the evidence"
    ]
    assert view.status == "awaiting_approval"  # the person sees the draft and the fixes


async def test_the_reviewers_fixes_go_back_to_the_writer(engine: AsyncEngine) -> None:
    reviews = [{"ok": False, "fixes": ["shipping_date: add it"]}, {"ok": True, "fixes": []}]
    w = _world(engine, Script(reviews=reviews))

    view = await w.rounds.start_round(DISPUTE_ID)

    assert (w.script.calls["writer"], w.script.calls["reviewer"]) == (2, 2)
    assert view.state["review"]["ok"] is True


async def test_approve_submits_once_with_the_rounds_key(engine: AsyncEngine) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)

    decided = await w.rounds.resume_round(view.thread_id, "approve")

    assert (decided.status, decided.outcome) == ("submitted", "won")
    assert list(w.processor.submissions) == [f"{DISPUTE_ID}:1"]
    assert w.processor.submissions[f"{DISPUTE_ID}:1"] == view.state["draft"]
    with pytest.raises(RoundRefused) as again:
        await w.rounds.resume_round(view.thread_id, "approve")
    assert again.value.code == "submitted"
    with pytest.raises(RoundRefused) as rerun:
        await w.rounds.start_round(DISPUTE_ID)
    assert rerun.value.code == "not_open"


async def test_a_repeated_submit_uses_the_same_key(engine: AsyncEngine) -> None:
    """If the run stopped after submitting but before its checkpoint, the submit node runs
    again: with the same key, so the processor answers as before and nothing is doubled."""
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)
    await w.rounds.resume_round(view.thread_id, "approve")
    compiled = w.rounds._graph
    config = {"configurable": {"thread_id": view.thread_id}}
    history = [s async for s in compiled.aget_state_history(config)]
    before_submit = next(s for s in history if s.next == ("submit",))

    await compiled.ainvoke(None, before_submit.config)

    keys = [a["idempotency_key"] for a in w.processor.server.called("submit_evidence")]
    assert keys == [f"{DISPUTE_ID}:1", f"{DISPUTE_ID}:1"]
    assert len(w.processor.submissions) == 1
    assert (await compiled.aget_state(config)).values["submission"] == {"status": "won"}


async def test_edit_changes_fields_then_submits(engine: AsyncEngine) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)
    changed = {"shipping_date": {"text": "Shipped 2026-10-30.", "sources": [f"order:{ORDER_ID}"]}}

    decided = await w.rounds.resume_round(view.thread_id, "edit", changed)

    submitted = w.processor.submissions[f"{DISPUTE_ID}:1"]
    assert submitted["shipping_date"] == changed["shipping_date"]
    assert submitted["shipping_tracking_number"] == view.state["draft"]["shipping_tracking_number"]
    assert decided.status == "submitted"


async def test_drop_submits_nothing_and_the_next_run_starts_fresh(engine: AsyncEngine) -> None:
    w = _world(engine)
    first = await w.rounds.start_round(DISPUTE_ID)
    with pytest.raises(RoundRefused) as busy:
        await w.rounds.start_round(DISPUTE_ID)
    assert busy.value.code == "awaiting_approval"

    dropped = await w.rounds.resume_round(first.thread_id, "drop")
    w.script._barrier = None  # a new run's agents meet again
    second = await w.rounds.start_round(DISPUTE_ID)

    assert dropped.status == "dropped"
    assert w.processor.submissions == {}
    assert second.thread_id == f"{DISPUTE_ID}:2"
    assert w.script.calls["supervisor"] == 2  # the agents ran again
    assert len(second.state["evidence"]) == len(first.state["evidence"])  # not added to
    assert "decision" not in second.state


async def test_a_dispute_the_processor_doesnt_know_is_refused(engine: AsyncEngine) -> None:
    w = _world(engine)

    with pytest.raises(RoundRefused) as refused:
        await w.rounds.start_round("dp_9999")

    assert refused.value.code == "not_found"
