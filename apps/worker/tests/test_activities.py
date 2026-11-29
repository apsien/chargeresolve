"""The activities over the real round functions, with scripted models and fake tools, in a
throwaway database: a run started from the command line is taken as it is, refusals carry
their code and aren't retried, settling says when a run's fate is still unknown, and the
issuer's decision is recorded."""

import logging
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from agents_fakes import DISPUTE_ID, Processor, Script, store
from alembic import command
from alembic.config import Config
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import create_engine, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment

from chargeresolve_agents.rounds import Rounds, _config
from chargeresolve_agents.wiring import Wired
from chargeresolve_agents.workflow import MODEL_REFUSED, REFUSED, Checked, Decide, Ran
from chargeresolve_db.models import Decision, DisputeRun
from chargeresolve_domain.errors import ModelRefused
from chargeresolve_worker.activities import DisputeActivities

pytestmark = pytest.mark.anyio

ALEMBIC_INI = Path(__file__).parents[3] / "libs" / "db" / "alembic.ini"
MERCHANT = "larkfield-outdoor"
RUN_1 = f"{MERCHANT}:{DISPUTE_ID}:run-1"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("chargeresolve_worker_test")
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


class World:
    def __init__(self, engine: AsyncEngine):
        self.processor = Processor()
        systems = Script().systems(store(), self.processor.server)
        self.rounds = Rounds(engine, systems, InMemorySaver(), MERCHANT, version="abc1234")
        wired = Wired(rounds=self.rounds, systems=systems, engine=engine, processor="processor")
        self.activities = DisputeActivities({MERCHANT: wired})
        self.env = ActivityEnvironment()


async def test_a_run_started_from_the_command_line_is_taken_as_it_is(
    engine: AsyncEngine,
) -> None:
    w = World(engine)
    await w.rounds.start_round(DISPUTE_ID)  # chargeresolve run

    ran: Ran = await w.env.run(w.activities.start_round, MERCHANT, DISPUTE_ID)

    assert (ran.thread_id, ran.status) == (RUN_1, "awaiting_approval")
    assert ran.deadline == w.processor.due.isoformat()
    run = await w.rounds.latest(DISPUTE_ID)
    assert run is not None and run.thread_id == RUN_1  # no second run


async def test_a_refusal_carries_its_code_and_isnt_retried(engine: AsyncEngine) -> None:
    w = World(engine)
    w.processor.status = "won"

    with pytest.raises(ApplicationError) as refused:
        await w.env.run(w.activities.start_round, MERCHANT, DISPUTE_ID)

    assert (refused.value.type, refused.value.details) == (REFUSED, ("not_open",))
    assert refused.value.non_retryable


async def test_a_decision_resumes_the_round(engine: AsyncEngine) -> None:
    w = World(engine)
    await w.env.run(w.activities.start_round, MERCHANT, DISPUTE_ID)

    ran: Ran = await w.env.run(
        w.activities.resume_round, MERCHANT, RUN_1, Decide("approve", "sam", "looks right")
    )

    assert (ran.status, ran.outcome) == ("submitted", "won")
    [decision] = await w.rounds.decisions(RUN_1)
    assert (decision.decided_by, decision.reason) == ("sam", "looks right")


async def test_settling_says_while_a_submissions_fate_is_unknown(engine: AsyncEngine) -> None:
    w = World(engine)
    await w.env.run(w.activities.start_round, MERCHANT, DISPUTE_ID)
    w.processor.lose_answer = True  # the submission arrives; its answer doesn't
    with pytest.raises(TimeoutError):
        await w.env.run(w.activities.resume_round, MERCHANT, RUN_1, Decide("approve", "sam"))

    early: Ran = await w.env.run(w.activities.settle, MERCHANT, DISPUTE_ID)
    async with engine.begin() as conn:  # 15 minutes on
        await conn.execute(
            update(Decision).values(decided_at=datetime.now(UTC) - timedelta(minutes=16))
        )
    later: Ran = await w.env.run(w.activities.settle, MERCHANT, DISPUTE_ID)

    assert (early.status, early.pending) == ("failed", True)
    assert (later.status, later.outcome, later.pending) == ("submitted", "won", False)


async def test_settling_after_the_deadline_expires_the_run(engine: AsyncEngine) -> None:
    w = World(engine)
    await w.env.run(w.activities.start_round, MERCHANT, DISPUTE_ID)
    w.processor.due = datetime.now(UTC) - timedelta(minutes=1)

    ran: Ran = await w.env.run(w.activities.settle, MERCHANT, DISPUTE_ID)

    assert (ran.thread_id, ran.status, ran.pending) == (RUN_1, "expired", False)
    [decision] = await w.rounds.decisions(RUN_1)
    assert (decision.decision, decision.decided_by) == ("drop", "deadline")


async def test_the_check_records_the_issuers_decision(engine: AsyncEngine) -> None:
    w = World(engine)
    await w.env.run(w.activities.start_round, MERCHANT, DISPUTE_ID)
    await w.env.run(w.activities.resume_round, MERCHANT, RUN_1, Decide("approve", "sam"))
    async with engine.begin() as conn:  # as if the issuer were still deciding
        await conn.execute(update(DisputeRun).values(outcome=None))
    w.processor.status = "under_review"

    waiting = await w.env.run(w.activities.check, MERCHANT, DISPUTE_ID)
    w.processor.status = "won"
    decided = await w.env.run(w.activities.check, MERCHANT, DISPUTE_ID)

    assert (waiting, decided) == (Checked(1), Checked(1, "won"))
    run = await w.rounds.latest(DISPUTE_ID)
    assert run is not None and run.outcome == "won"


async def test_the_check_says_when_the_processor_reopened_the_dispute(
    engine: AsyncEngine,
) -> None:
    w = World(engine)
    await w.env.run(w.activities.start_round, MERCHANT, DISPUTE_ID)
    await w.env.run(w.activities.resume_round, MERCHANT, RUN_1, Decide("approve", "sam"))
    w.processor.reopen()

    checked = await w.env.run(w.activities.check, MERCHANT, DISPUTE_ID)
    ran: Ran = await w.env.run(w.activities.start_round, MERCHANT, DISPUTE_ID)

    assert checked == Checked(2)
    assert (ran.thread_id, ran.round, ran.status) == (
        f"{MERCHANT}:{DISPUTE_ID}:run-2",
        2,
        "awaiting_approval",
    )


async def test_a_reminder_is_a_log_line(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    w = World(engine)
    with caplog.at_level(logging.WARNING):
        await w.env.run(w.activities.remind, MERCHANT, DISPUTE_ID, RUN_1, 24)

    assert f"Reminder: {RUN_1} awaits approval; {DISPUTE_ID}'s deadline is in 24 hours" in (
        caplog.text
    )


async def test_forgetting_a_dispute_deletes_its_checkpoints(engine: AsyncEngine) -> None:
    w = World(engine)
    await w.env.run(w.activities.start_round, MERCHANT, DISPUTE_ID)

    await w.env.run(w.activities.forget, MERCHANT, DISPUTE_ID)

    assert (await w.rounds._graph.aget_state(_config(RUN_1))).values == {}
    run = await w.rounds.latest(DISPUTE_ID)
    assert run is not None and run.status == "awaiting_approval"  # the record stays


async def test_a_start_refused_for_a_limit_carries_the_limit_and_the_deadline(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = World(engine)

    async def refused(dispute_id: str) -> None:
        raise ModelRefused("budget_exceeded", "the daily budget is used up", "daily")

    monkeypatch.setattr(w.rounds, "start_round", refused)

    with pytest.raises(ApplicationError) as caught:
        await w.env.run(w.activities.start_round, MERCHANT, DISPUTE_ID)

    assert caught.value.type == MODEL_REFUSED and caught.value.non_retryable
    assert caught.value.details == (
        "budget_exceeded",
        "daily",
        w.processor.due.isoformat(),
    )
