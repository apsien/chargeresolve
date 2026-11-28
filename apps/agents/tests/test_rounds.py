"""A round through the graph with scripted models and fake tools: the evidence agents in
parallel, the minimum sets, the checks in code, the reviewer's limit, approval, one
submission per round, a fresh run after a drop, the decisions recorded before the processor
is called, deadlines, settling unfinished runs, and fight or accept. The runs are recorded
in a throwaway database."""

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from agents_fakes import DISPUTE_ID, ORDER_ID, TRACKING, Processor, Script, store
from alembic import command
from alembic.config import Config
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import create_engine, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from chargeresolve_agents.rounds import RoundRefused, Rounds, _config
from chargeresolve_db.models import Decision, DisputeRun
from chargeresolve_policy.rules import Policy, load_policy

pytestmark = pytest.mark.anyio
ALEMBIC_INI = Path(__file__).parents[3] / "libs" / "db" / "alembic.ini"
MERCHANT = "larkfield-outdoor"
RUN_1, RUN_2 = f"{MERCHANT}:{DISPUTE_ID}:run-1", f"{MERCHANT}:{DISPUTE_ID}:run-2"
KEY = f"{DISPUTE_ID}:round-1"
POLICY = load_policy(Path(__file__).parents[3] / "config" / "merchants" / MERCHANT / "policy.yaml")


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
        await conn.execute(text("DELETE FROM decisions"))
        await conn.execute(text("DELETE FROM dispute_runs"))
    yield engine
    await engine.dispose()


@dataclass
class World:
    rounds: Rounds
    script: Script
    processor: Processor
    store: object


def _world(
    engine: AsyncEngine,
    script: Script | None = None,
    text_limit: int | None = None,
    policy: Policy | None = None,
    processor: Processor | None = None,
) -> World:
    script = script or Script()
    processor = processor or Processor()
    store_ = store()
    systems = replace(script.systems(store_, processor.server), text_limit=text_limit)
    rounds = Rounds(engine, systems, InMemorySaver(), MERCHANT, version="abc1234", policy=policy)
    return World(rounds, script, processor, store_)


async def test_a_round_runs_to_approval_with_evidence_from_four_agents_at_once(
    engine: AsyncEngine,
) -> None:
    w = _world(engine)  # the script's barrier fails unless the four agents run together

    view = await w.rounds.start_round(DISPUTE_ID)

    assert (view.thread_id, view.status) == (RUN_1, "awaiting_approval")
    agents = sorted({i["agent"] for i in view.state["evidence"]})
    assert agents == ["conversations", "history", "order", "shipping"]
    sources = {i["source"] for i in view.state["evidence"]}
    assert {f"pod:{ORDER_ID}-F1", "message:cv_00042:1"} <= sources  # carrier and support
    assert view.state["draft"]["shipping_tracking_number"]["sources"] == [TRACKING]
    assert view.state["review"] == {"ok": True, "fixes": [], "by": "model"}
    assert w.processor.submissions == {}
    assert await w.rounds.awaiting(DISPUTE_ID) == RUN_1
    run = await w.rounds.latest(DISPUTE_ID)
    assert run is not None and run.version == "abc1234"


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


async def test_the_reason_codes_minimum_set_always_runs(engine: AsyncEngine) -> None:
    script = Script(
        agents=["order"], parallel=2, minimum={"product_not_received": ["shipping", "order"]}
    )
    w = _world(engine, script)

    view = await w.rounds.start_round(DISPUTE_ID)

    assert view.state["agents"] == ["order", "shipping"]  # shipping added to the choice
    assert {i["agent"] for i in view.state["evidence"]} == {"order", "shipping"}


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


async def test_each_drafts_review_is_read_from_the_checkpoints(engine: AsyncEngine) -> None:
    reviews = [{"ok": False, "fixes": ["shipping_date: add it"]}, {"ok": True, "fixes": []}]
    w = _world(engine, Script(reviews=reviews))
    view = await w.rounds.start_round(DISPUTE_ID)
    await w.rounds.resume_round(view.thread_id, "approve", by="sam")

    assert await w.rounds.reviews(view.thread_id) == [
        {"ok": False, "fixes": ["shipping_date: add it"], "by": "model"},
        {"ok": True, "fixes": [], "by": "model"},
    ]


async def test_approve_submits_once_with_the_rounds_key(engine: AsyncEngine) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)

    decided = await w.rounds.resume_round(view.thread_id, "approve", by="sam")

    assert (decided.status, decided.outcome) == ("submitted", "won")
    assert list(w.processor.submissions) == [KEY]
    assert w.processor.submissions[KEY] == view.state["draft"]
    with pytest.raises(RoundRefused) as again:
        await w.rounds.resume_round(view.thread_id, "approve", by="sam")
    assert again.value.code == "submitted"
    with pytest.raises(RoundRefused) as rerun:
        await w.rounds.start_round(DISPUTE_ID)
    assert rerun.value.code == "not_open"


async def test_a_repeated_submit_finds_the_submission_and_doesnt_send_again(
    engine: AsyncEngine,
) -> None:
    """If the run stopped after submitting but before its checkpoint, the submit node runs
    again: it finds this round's submission at the processor, and sends nothing."""
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)
    await w.rounds.resume_round(view.thread_id, "approve", by="sam")
    compiled = w.rounds._graph
    config = {"configurable": {"thread_id": view.thread_id}}
    history = [s async for s in compiled.aget_state_history(config)]
    before_submit = next(s for s in history if s.next == ("submit",))

    await compiled.ainvoke(None, before_submit.config)

    keys = [a["idempotency_key"] for a in w.processor.server.called("submit_evidence")]
    assert keys == [KEY]
    assert len(w.processor.submissions) == 1
    assert (await compiled.aget_state(config)).values["submission"]["status"] == "won"


async def test_edit_changes_fields_then_submits(engine: AsyncEngine) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)
    changed = {"shipping_date": {"text": "Shipped 2026-10-30.", "sources": [f"order:{ORDER_ID}"]}}

    decided = await w.rounds.resume_round(view.thread_id, "edit", changed, by="sam")

    submitted = w.processor.submissions[KEY]
    assert submitted["shipping_date"] == changed["shipping_date"]
    assert submitted["shipping_tracking_number"] == view.state["draft"]["shipping_tracking_number"]
    assert decided.status == "submitted"


async def test_drop_submits_nothing_and_the_next_run_starts_fresh(engine: AsyncEngine) -> None:
    w = _world(engine)
    first = await w.rounds.start_round(DISPUTE_ID)
    with pytest.raises(RoundRefused) as busy:
        await w.rounds.start_round(DISPUTE_ID)
    assert busy.value.code == "awaiting_approval"

    dropped = await w.rounds.resume_round(first.thread_id, "drop", by="sam")
    w.script._barrier = None  # a new run's agents meet again
    second = await w.rounds.start_round(DISPUTE_ID)

    assert dropped.status == "dropped"
    assert w.processor.submissions == {}
    assert second.thread_id == RUN_2
    assert w.script.calls["supervisor"] == 2  # the agents ran again
    assert len(second.state["evidence"]) == len(first.state["evidence"])  # not added to
    assert "decision" not in second.state


async def test_a_dispute_the_processor_doesnt_know_is_refused(engine: AsyncEngine) -> None:
    w = _world(engine)

    with pytest.raises(RoundRefused) as refused:
        await w.rounds.start_round("dp_9999")

    assert refused.value.code == "not_found"


# The decisions, recorded before the processor is called.


async def test_an_approve_is_recorded_before_the_call_and_answered_after(
    engine: AsyncEngine,
) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)

    await w.rounds.resume_round(view.thread_id, "approve", by="sam")

    [row] = await w.rounds.decisions(RUN_1)
    assert (row.decision, row.decided_by, row.idempotency_key) == ("approve", "sam", KEY)
    assert row.fields == row.draft_fields == view.state["draft"]
    assert row.review == {"ok": True, "fixes": [], "by": "model"}
    assert row.answer == "answered"
    assert row.processor_answer is not None and row.processor_answer["status"] == "won"
    assert row.waited_s is not None and row.waited_s >= 0
    assert row.answered_at is not None


async def test_a_drop_needs_no_answer_and_keeps_the_reason_masked(engine: AsyncEngine) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)

    await w.rounds.resume_round(
        view.thread_id, "drop", by="sam", reason="Customer called from 555-201-7788"
    )

    [row] = await w.rounds.decisions(RUN_1)
    assert (row.decision, row.answer, row.idempotency_key) == ("drop", "none_needed", None)
    assert row.reason == "Customer called from [PHONE]"
    assert row.draft_fields == view.state["draft"]  # what the analyst was shown


async def test_the_signers_name_is_sent_to_mask_and_masked_in_the_decision(
    engine: AsyncEngine,
) -> None:
    script = Script()
    script.draft = [
        {
            "field": "shipping_tracking_number",
            "text": "Signed for by J. Rivera.",
            "sources": [TRACKING],
        }
    ]
    w = _world(engine, script)
    view = await w.rounds.start_round(DISPUTE_ID)

    await w.rounds.resume_round(
        view.thread_id, "drop", by="sam", reason="Rivera says it was a gift"
    )

    assert script.known["supervisor"] == [[]]  # before any record
    assert script.known["writer"] == [["J. Rivera"]]  # after the proof of delivery
    [row] = await w.rounds.decisions(RUN_1)
    assert row.draft_fields is not None and row.reason == "[NAME] says it was a gift"
    assert row.draft_fields["shipping_tracking_number"]["text"] == "Signed for by [NAME]."
    assert view.state["draft"]["shipping_tracking_number"]["text"] == "Signed for by J. Rivera."


async def test_an_approve_sends_the_signers_name_and_masks_only_the_draft_as_shown(
    engine: AsyncEngine,
) -> None:
    script = Script()
    script.draft = [
        {
            "field": "shipping_tracking_number",
            "text": "Signed for by J. Rivera.",
            "sources": [TRACKING],
        }
    ]
    w = _world(engine, script)
    view = await w.rounds.start_round(DISPUTE_ID)

    await w.rounds.resume_round(view.thread_id, "approve", by="sam")

    [row] = await w.rounds.decisions(RUN_1)
    assert row.fields is not None and row.draft_fields is not None
    assert row.fields["shipping_tracking_number"]["text"] == "Signed for by J. Rivera."
    assert row.draft_fields["shipping_tracking_number"]["text"] == "Signed for by [NAME]."


async def test_an_edit_is_checked_with_warnings_and_an_empty_field_is_left_out(
    engine: AsyncEngine,
) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)
    changed = {
        "shipping_date": {"text": "Shipped 2026-10-30.", "sources": ["order:LO-1"]},
        "product_description": {"text": " ", "sources": []},
        "uncategorized_text": {"text": "Called the customer.", "sources": []},
    }

    decided = await w.rounds.resume_round(view.thread_id, "edit", changed, by="sam")

    assert decided.warnings == (
        "shipping_date: order:LO-1 is not a source in the evidence",
        "product_description: empty, so it is left out",
        "uncategorized_text: cites no source",
    )
    submitted = w.processor.submissions[KEY]
    assert "product_description" not in submitted  # emptied by the analyst
    assert submitted["uncategorized_text"]["text"] == "Called the customer."
    [row] = await w.rounds.decisions(RUN_1)
    assert row.edited_fields == ["product_description", "shipping_date", "uncategorized_text"]
    assert row.warnings == list(decided.warnings)
    assert row.fields == submitted


# Deadlines.


async def test_no_round_starts_after_the_deadline(engine: AsyncEngine) -> None:
    w = _world(engine)
    w.processor.due = datetime.now(UTC) - timedelta(hours=1)

    with pytest.raises(RoundRefused) as refused:
        await w.rounds.start_round(DISPUTE_ID)

    assert refused.value.code == "deadline_passed"


async def test_after_the_deadline_only_drop_is_accepted(engine: AsyncEngine) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)
    await _set_deadline(w, engine, view.thread_id, datetime.now(UTC) - timedelta(minutes=1))

    with pytest.raises(RoundRefused) as refused:
        await w.rounds.resume_round(view.thread_id, "approve", by="sam")
    dropped = await w.rounds.resume_round(view.thread_id, "drop", by="sam")

    assert refused.value.code == "deadline_passed"
    assert dropped.status == "dropped"
    assert w.processor.submissions == {}


async def test_a_run_awaiting_approval_past_the_deadline_is_settled_as_expired(
    engine: AsyncEngine,
) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)
    w.processor.due = datetime.now(UTC) - timedelta(minutes=1)
    dispute = await w.processor.server.call("get_dispute", {"dispute_id": DISPUTE_ID})

    changes = await w.rounds.settle(dispute)

    assert changes == [f"{RUN_1}: expired: the deadline passed while it awaited approval"]
    run = await w.rounds.latest(DISPUTE_ID)
    assert run is not None and run.status == "expired"
    [row] = await w.rounds.decisions(RUN_1)
    assert (row.decision, row.decided_by, row.answer) == ("drop", "deadline", "none_needed")
    assert row.draft_fields == view.state["draft"]  # the draft nobody acted on


# Settling unfinished runs.


async def test_a_lost_answer_is_settled_from_the_processors_record(engine: AsyncEngine) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)
    w.processor.lose_answer = True  # the submission arrives; its answer doesn't

    with pytest.raises(TimeoutError):
        await w.rounds.resume_round(view.thread_id, "approve", by="sam")
    with pytest.raises(RoundRefused) as waiting:
        await w.rounds.start_round(DISPUTE_ID)
    await _age_decisions(engine, minutes=16)
    with pytest.raises(RoundRefused) as closed:
        await w.rounds.start_round(DISPUTE_ID)

    assert waiting.value.code == "fate_unknown"  # 15 minutes for the call to finish
    assert closed.value.code == "not_open"  # settled first, then the dispute is won
    run = await w.rounds.latest(DISPUTE_ID)
    assert run is not None and (run.status, run.outcome) == ("submitted", "won")
    [row] = await w.rounds.decisions(RUN_1)
    assert row.answer == "answered"
    assert len(w.processor.submissions) == 1


async def test_a_submission_that_never_arrived_is_settled_as_not_sent(
    engine: AsyncEngine,
) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)
    w.processor.unreachable = True

    with pytest.raises(TimeoutError):
        await w.rounds.resume_round(view.thread_id, "approve", by="sam")
    await _age_decisions(engine, minutes=16)
    w.script._barrier = None
    second = await w.rounds.start_round(DISPUTE_ID)

    assert second.thread_id == RUN_2
    [row] = await w.rounds.decisions(RUN_1)
    assert (row.answer, row.processor_answer) == ("not_sent", None)


async def test_a_run_that_stopped_running_is_settled_as_failed(engine: AsyncEngine) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)
    async with engine.begin() as conn:  # as if the process died mid-round
        await conn.execute(
            update(DisputeRun)
            .where(DisputeRun.thread_id == view.thread_id)
            .values(status="running", status_changed_at=datetime.now(UTC) - timedelta(minutes=16))
        )
    w.script._barrier = None

    second = await w.rounds.start_round(DISPUTE_ID)

    assert second.thread_id == RUN_2
    async with engine.connect() as conn:
        status = await conn.scalar(
            text("SELECT status FROM dispute_runs WHERE thread_id = :t"), {"t": RUN_1}
        )
    assert status == "failed"


async def test_submit_refuses_when_another_run_of_the_round_may_have_submitted(
    engine: AsyncEngine,
) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)
    w.processor.lose_answer = True
    with pytest.raises(TimeoutError):
        await w.rounds.resume_round(view.thread_id, "approve", by="sam")

    refusal = await w.rounds._before_submit(RUN_2, DISPUTE_ID, KEY)

    assert refusal is not None and refusal["refused"] == "round_already_answered"
    run = await w.rounds.latest(DISPUTE_ID)
    assert run is not None and run.status == "submitted"  # the other run, settled


async def _set_deadline(w: World, engine: AsyncEngine, thread_id: str, due: datetime) -> None:
    """Moves the deadline in the processor and in the run's saved dispute."""
    w.processor.due = due
    compiled = w.rounds._graph
    config = {"configurable": {"thread_id": thread_id}}
    dispute = (await compiled.aget_state(config)).values["dispute"]
    await compiled.aupdate_state(
        config, {"dispute": {**dispute, "evidence_due_by": due.isoformat()}}
    )


async def _age_decisions(engine: AsyncEngine, minutes: int) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            update(Decision).values(decided_at=datetime.now(UTC) - timedelta(minutes=minutes))
        )


# Fight or accept.

NO_MESSAGES = ["order", "shipping", "history"]  # no conversations: the customer wrote nothing


async def test_with_no_usable_evidence_the_rules_alone_recommend_accepting(
    engine: AsyncEngine,
) -> None:
    # The fakes' delivery has no place, so it isn't in the order's city: no requirement met.
    w = _world(engine, Script(agents=NO_MESSAGES, parallel=3))

    view = await w.rounds.start_round(DISPUTE_ID)

    assessment = view.state["assessment"]
    assert (assessment["recommendation"], assessment["by"]) == ("accept", "rules")
    assert not assessment["rules"]["usable"]
    assert "assessor" not in w.script.calls and "writer" not in w.script.calls
    assert view.status == "awaiting_approval" and not view.state.get("draft")


async def test_approve_and_edit_are_refused_without_a_draft(engine: AsyncEngine) -> None:
    w = _world(engine, Script(agents=NO_MESSAGES, parallel=3))
    view = await w.rounds.start_round(DISPUTE_ID)

    for action in ("approve", "edit"):
        with pytest.raises(RoundRefused) as refused:
            await w.rounds.resume_round(view.thread_id, action, {}, by="sam")  # type: ignore[arg-type]
        assert refused.value.code == "no_draft"
    assert await w.rounds.decisions(RUN_1) == []


async def test_accept_accepts_at_the_processor_once_and_is_recorded(engine: AsyncEngine) -> None:
    w = _world(engine, Script(agents=NO_MESSAGES, parallel=3))
    view = await w.rounds.start_round(DISPUTE_ID)

    decided = await w.rounds.resume_round(view.thread_id, "accept", by="sam")

    assert (decided.status, decided.outcome) == ("accepted", "lost")
    assert w.processor.server.called("accept_dispute") == [{"dispute_id": DISPUTE_ID}]
    assert w.processor.server.called("submit_evidence") == []
    [row] = await w.rounds.decisions(RUN_1)
    assert (row.decision, row.recommendation, row.answer) == ("accept", "accept", "answered")
    assert row.idempotency_key == KEY
    assert row.assessment is not None and row.assessment["by"] == "rules"
    with pytest.raises(RoundRefused) as again:
        await w.rounds.start_round(DISPUTE_ID)
    assert again.value.code == "not_open"


async def test_with_evidence_the_assessor_decides_and_a_fight_is_drafted(
    engine: AsyncEngine,
) -> None:
    w = _world(engine)  # the customer's message is usable evidence

    view = await w.rounds.start_round(DISPUTE_ID)

    assessment = view.state["assessment"]
    assert (assessment["recommendation"], assessment["by"]) == ("fight", "assessor")
    assert assessment["sources"] == [TRACKING]
    assert assessment["rules"]["messages"] == ["message:cv_00042:1"]
    assert w.script.calls["assessor"] == 1 and w.script.calls["writer"] == 1
    assert view.state["draft"]


async def test_the_assessor_sees_the_messages_in_full_and_its_unknown_sources_are_flagged(
    engine: AsyncEngine,
) -> None:
    script = Script(
        assessment={"decision": "accept", "reason": "Damaged.", "sources": ["message:nope:1"]}
    )
    w = _world(engine, script)

    view = await w.rounds.start_round(DISPUTE_ID)

    [request] = script.inputs["assessor"]
    assert '"text": "It arrived."' in request  # the message record itself
    assessment = view.state["assessment"]
    assert (assessment["recommendation"], assessment["sources"]) == ("accept", [])
    assert assessment["flagged"] == ["message:nope:1"]
    assert "writer" not in script.calls


async def test_fight_overrides_an_accept_then_the_draft_comes_back_for_approval(
    engine: AsyncEngine,
) -> None:
    w = _world(engine, Script(agents=NO_MESSAGES, parallel=3))
    view = await w.rounds.start_round(DISPUTE_ID)

    fought = await w.rounds.resume_round(view.thread_id, "fight", by="sam")
    approved = await w.rounds.resume_round(view.thread_id, "approve", by="sam")

    assert fought.status == "awaiting_approval" and fought.state["draft"]
    assert (approved.status, approved.outcome) == ("submitted", "won")
    rows = await w.rounds.decisions(RUN_1)
    assert [(r.decision, r.recommendation, r.answer) for r in rows] == [
        ("fight", "accept", "none_needed"),
        ("approve", "accept", "answered"),  # an override of the recommendation, counted
    ]


async def test_fight_is_refused_once_there_is_a_draft(engine: AsyncEngine) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)

    with pytest.raises(RoundRefused) as refused:
        await w.rounds.resume_round(view.thread_id, "fight", by="sam")

    assert refused.value.code == "already_drafted"


async def test_accept_is_offered_on_a_fight_recommendation(engine: AsyncEngine) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)

    decided = await w.rounds.resume_round(view.thread_id, "accept", by="sam")

    assert decided.status == "accepted"
    [row] = await w.rounds.decisions(RUN_1)
    assert (row.decision, row.recommendation) == ("accept", "fight")


async def test_a_failed_required_agent_makes_the_round_incomplete(engine: AsyncEngine) -> None:
    script = Script(looping={"shipping"}, minimum={"product_not_received": ["shipping"]})
    w = _world(engine, script)

    view = await w.rounds.start_round(DISPUTE_ID)

    assessment = view.state["assessment"]
    assert (assessment["recommendation"], assessment["by"]) == (None, "incomplete")
    assert "shipping" in assessment["reason"]
    assert "assessor" not in script.calls and not view.state.get("draft")
    dropped = await w.rounds.resume_round(view.thread_id, "drop", by="evals")
    assert dropped.status == "dropped"
    [row] = await w.rounds.decisions(RUN_1)
    assert row.recommendation is None and row.assessment is not None


async def test_the_writer_is_given_the_networks_rules_and_the_reviewer_the_cited_records(
    engine: AsyncEngine,
) -> None:
    passage = {"id": "pnr#x", "document": "pnr", "heading": "Tracking", "text": "Cite it."}
    script = Script(passages=[passage])
    w = _world(engine, script)

    view = await w.rounds.start_round(DISPUTE_ID)

    assert view.state["passages"] == [passage]
    [query] = script.queries
    assert query.startswith("product not received:") and "carrier tracking" in query
    assert '"text": "Cite it."' in script.inputs["writer"][0]
    assert '"cited_records"' in script.inputs["reviewer"][0]
    assert f'"{TRACKING}": {{' in script.inputs["reviewer"][0]


async def test_a_failed_search_leaves_the_writer_without_the_rules(engine: AsyncEngine) -> None:
    w = _world(engine, Script(passages=[], search_fails=True))

    view = await w.rounds.start_round(DISPUTE_ID)

    assert view.state["passages"] == [] and view.state["draft"]


async def test_the_submission_labels_each_cited_source(engine: AsyncEngine) -> None:
    w = _world(engine)
    view = await w.rounds.start_round(DISPUTE_ID)

    await w.rounds.resume_round(view.thread_id, "approve", by="sam")

    [sent] = w.processor.server.called("submit_evidence")
    cited = {s for f in view.state["draft"].values() for s in f["sources"]}
    assert set(sent["sources"]) == cited
    assert sent["sources"][TRACKING]["label"].startswith("Tracking event ")


async def test_more_text_than_the_processor_takes_goes_back_to_the_writer_then_is_refused(
    engine: AsyncEngine,
) -> None:
    w = _world(engine, text_limit=10)

    view = await w.rounds.start_round(DISPUTE_ID)
    with pytest.raises(RoundRefused) as refused:
        await w.rounds.resume_round(view.thread_id, "approve", by="sam")
    short = {name: {**f, "text": ""} for name, f in view.state["draft"].items()}
    short["shipping_tracking_number"] = {"text": "1Z999", "sources": [TRACKING]}
    decided = await w.rounds.resume_round(view.thread_id, "edit", short, by="sam")

    assert w.script.calls["writer"] == 3
    assert view.state["review"]["by"] == "code"
    assert "the processor takes at most 10 in all" in view.state["review"]["fixes"][-1]
    assert refused.value.code == "too_long"
    assert decided.status == "submitted"
    assert w.processor.submissions[KEY] == {
        "shipping_tracking_number": short["shipping_tracking_number"]
    }


# The merchant's policy: under $50 not fought; over $300 or fraudulent, a person decides;
# otherwise a draft the reviewer passed is submitted without one.


async def test_a_dispute_below_the_minimum_is_accepted_by_policy_with_no_agents(
    engine: AsyncEngine,
) -> None:
    w = _world(engine, policy=POLICY, processor=Processor(amount="29.50 USD"))

    view = await w.rounds.start_round(DISPUTE_ID)

    assert (view.thread_id, view.status, view.outcome) == (RUN_1, "accepted", "lost")
    assert view.policy is not None and view.policy["rule"] == "policy:below_minimum"
    assert w.script.calls == {}  # no model was called
    assert w.processor.server.called("accept_dispute") == [{"dispute_id": DISPUTE_ID}]
    [row] = await w.rounds.decisions(RUN_1)
    assert (row.decision, row.decided_by, row.answer) == (
        "accept",
        "policy:below_minimum",
        "answered",
    )
    assert row.idempotency_key == KEY and row.recommendation is None
    run = await w.rounds.latest(DISPUTE_ID)
    assert run is not None and (run.status, run.outcome) == ("accepted", "lost")
    with pytest.raises(RoundRefused) as again:
        await w.rounds.start_round(DISPUTE_ID)
    assert again.value.code == "not_open"


async def test_a_policy_accept_whose_answer_is_lost_is_settled_like_any_other(
    engine: AsyncEngine,
) -> None:
    processor = Processor(amount="29.50 USD", lose_answer=True)
    w = _world(engine, policy=POLICY, processor=processor)
    with pytest.raises(TimeoutError):
        await w.rounds.start_round(DISPUTE_ID)
    await _age_runs(engine, minutes=20)

    changes = await w.rounds.settle(
        await w.processor.server.call("get_dispute", {"dispute_id": DISPUTE_ID})
    )

    assert changes == [f"{RUN_1}: accepted: the processor has it accepted"]


async def test_a_passed_draft_is_submitted_by_policy_with_the_draft_and_review_kept(
    engine: AsyncEngine,
) -> None:
    w = _world(engine, policy=POLICY)

    view = await w.rounds.start_round(DISPUTE_ID)

    assert (view.status, view.outcome) == ("submitted", "won")
    assert view.policy is not None
    assert (view.policy["outcome"], view.policy["rule"]) == ("allow", "policy:default")
    assert list(w.processor.submissions) == [KEY]
    [row] = await w.rounds.decisions(RUN_1)
    assert (row.decision, row.decided_by, row.recommendation) == (
        "approve",
        "policy:default",
        "fight",
    )
    assert row.fields == view.state["draft"] and row.draft_fields == view.state["draft"]
    assert row.review == {"ok": True, "fixes": [], "by": "model"}


@pytest.mark.parametrize(
    ("amount", "reason", "rule"),
    [
        ("300.01 USD", "product_not_received", "large_amount"),
        ("84.00 USD", "fraudulent", "fraudulent"),
    ],
)
async def test_the_policy_can_require_a_person(
    engine: AsyncEngine, amount: str, reason: str, rule: str
) -> None:
    processor = Processor(amount=amount, reason_code=reason)
    w = _world(engine, policy=POLICY, processor=processor)

    view = await w.rounds.start_round(DISPUTE_ID)

    assert view.status == "awaiting_approval" and view.state["draft"]
    assert view.policy is not None
    assert (view.policy["outcome"], view.policy["rule"]) == ("require_approval", f"policy:{rule}")
    assert w.processor.submissions == {}
    assert await w.rounds.decisions(RUN_1) == []


async def test_a_draft_with_fixes_left_goes_to_a_person_whatever_the_policy(
    engine: AsyncEngine,
) -> None:
    fixes = {"ok": False, "fixes": ["shipping_date: add it"]}
    w = _world(engine, Script(reviews=[fixes] * 3), policy=POLICY)

    view = await w.rounds.start_round(DISPUTE_ID)

    assert (view.status, view.policy) == ("awaiting_approval", None)
    assert w.processor.submissions == {}


async def test_an_accept_recommendation_goes_to_a_person_whatever_the_policy(
    engine: AsyncEngine,
) -> None:
    w = _world(engine, Script(agents=NO_MESSAGES, parallel=3), policy=POLICY)

    view = await w.rounds.start_round(DISPUTE_ID)

    assert view.state["assessment"]["recommendation"] == "accept"
    assert (view.status, view.policy) == ("awaiting_approval", None)
    assert w.processor.server.called("accept_dispute") == []


async def _age_runs(engine: AsyncEngine, minutes: int) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            update(DisputeRun).values(
                status_changed_at=datetime.now(UTC) - timedelta(minutes=minutes)
            )
        )


# For the dispute's workflow.


async def test_a_runs_view_is_read_back_from_its_record_and_checkpoint(
    engine: AsyncEngine,
) -> None:
    w = _world(engine)
    started = await w.rounds.start_round(DISPUTE_ID)

    view = await w.rounds.view(RUN_1)

    assert (view.dispute_id, view.thread_id, view.round, view.run) == (DISPUTE_ID, RUN_1, 1, 1)
    assert (view.status, view.outcome) == ("awaiting_approval", None)
    assert view.state["draft"] == started.state["draft"]


async def test_the_issuers_later_decision_is_recorded_on_the_submitted_run(
    engine: AsyncEngine,
) -> None:
    w = _world(engine)
    await w.rounds.start_round(DISPUTE_ID)
    await w.rounds.resume_round(RUN_1, "approve", by="sam")
    async with engine.begin() as conn:  # as if the issuer were still deciding
        await conn.execute(update(DisputeRun).values(outcome=None))
    w.processor.status = "under_review"
    reviewing = await w.processor.server.call("get_dispute", {"dispute_id": DISPUTE_ID})

    assert await w.rounds.record_outcome(reviewing) is None
    run = await w.rounds.latest(DISPUTE_ID)
    assert run is not None and (run.status, run.outcome) == ("submitted", None)

    w.processor.status = "lost"
    decided = await w.processor.server.call("get_dispute", {"dispute_id": DISPUTE_ID})
    assert await w.rounds.record_outcome(decided) == "lost"
    run = await w.rounds.latest(DISPUTE_ID)
    assert run is not None and (run.status, run.outcome) == ("submitted", "lost")


async def test_a_reopened_dispute_gets_a_second_round_with_its_own_key(
    engine: AsyncEngine,
) -> None:
    w = _world(engine)
    await w.rounds.start_round(DISPUTE_ID)
    await w.rounds.resume_round(RUN_1, "approve", by="sam")
    w.processor.reopen()  # the first round lost, and another response allowed
    w.script._barrier = None

    second = await w.rounds.start_round(DISPUTE_ID)
    sent = await w.rounds.resume_round(second.thread_id, "approve", by="sam")

    assert (second.thread_id, second.round, second.status) == (RUN_2, 2, "awaiting_approval")
    assert sent.status == "submitted"
    assert list(w.processor.submissions) == [KEY, f"{DISPUTE_ID}:round-2"]
    [decision] = await w.rounds.decisions(RUN_2)
    assert decision.idempotency_key == f"{DISPUTE_ID}:round-2"


async def test_a_reopened_dispute_records_the_first_rounds_loss(engine: AsyncEngine) -> None:
    w = _world(engine)
    await w.rounds.start_round(DISPUTE_ID)
    await w.rounds.resume_round(RUN_1, "approve", by="sam")
    async with engine.begin() as conn:  # as if the issuer were still deciding
        await conn.execute(update(DisputeRun).values(outcome=None))
    w.processor.reopen()
    reopened = await w.processor.server.call("get_dispute", {"dispute_id": DISPUTE_ID})

    assert await w.rounds.record_outcome(reopened) is None  # round 2: not yet decided
    run = await w.rounds.latest(DISPUTE_ID)
    assert run is not None and (run.round, run.outcome) == (1, "lost")


async def test_a_closed_disputes_checkpoints_are_deleted_and_its_records_kept(
    engine: AsyncEngine,
) -> None:
    w = _world(engine)
    await w.rounds.start_round(DISPUTE_ID)
    await w.rounds.resume_round(RUN_1, "drop", by="sam")
    w.script._barrier = None
    await w.rounds.start_round(DISPUTE_ID)
    await w.rounds.resume_round(RUN_2, "approve", by="sam")

    assert await w.rounds.forget(DISPUTE_ID) == 2

    for thread_id in (RUN_1, RUN_2):
        assert (await w.rounds._graph.aget_state(_config(thread_id))).values == {}
        assert await w.rounds.decisions(thread_id)
    run = await w.rounds.latest(DISPUTE_ID)
    assert run is not None and (run.status, run.outcome) == ("submitted", "won")
