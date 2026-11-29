"""The workflows in Temporal's time-skipping test environment (no real waiting), with
activities that answer as scripted and record their calls. The activities' functions are
tested against the database in apps/agents/tests (test_rounds.py, test_intake.py)."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import Client, WorkflowHandle, WorkflowUpdateFailedError
from temporalio.exceptions import ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from chargeresolve_agents.workflow import (
    DECIDE,
    MODEL_REFUSED,
    REFUSED,
    STATE,
    Checked,
    Decide,
    DisputeInput,
    Ran,
    State,
    dispute_id,
)
from chargeresolve_worker.workflows import SETTLE_WAIT, DisputeWorkflow, IntakeWorkflow

# A hung test (Temporal's test server, a worker that doesn't shut down) fails with a stack
# dump instead of blocking the run; "thread" stops a hang inside the SDK's native code too.
pytestmark = [pytest.mark.anyio, pytest.mark.timeout(60, method="thread")]

MERCHANT = "larkfield-outdoor"
Answer = Ran | Checked | str | None | Exception


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


def refused(code: str, message: str = "refused") -> ApplicationError:
    return ApplicationError(message, code, type=REFUSED, non_retryable=True)


def over(limit: str, due: str | None) -> ApplicationError:
    """A start refused by the gateway for a limit, as the activity raises it."""
    kind = "rate_limited" if limit == "rate" else "budget_exceeded"
    return ApplicationError(
        f"{kind}: over the {limit} limit",
        kind,
        limit,
        due,
        type=MODEL_REFUSED,
        non_retryable=True,
    )


@dataclass
class Steps:
    """Activities by the workflows' names, answering in turn from their lists (an exception
    is raised); every call is recorded."""

    starts: list[Answer] = field(default_factory=list)
    resumes: list[Answer] = field(default_factory=list)
    settles: list[Answer] = field(default_factory=list)
    checks: list[Answer] = field(default_factory=list)
    polls: list[list[str]] = field(default_factory=list)
    calls: list[tuple[Any, ...]] = field(default_factory=list)
    gate: asyncio.Event | None = None  # start_round waits for it, when given

    def _next(self, answers: list[Answer]) -> Any:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    @activity.defn(name="poll")
    async def poll(self, merchant: str) -> list[str]:
        self.calls.append(("poll", merchant))
        return self.polls.pop(0)

    @activity.defn(name="start_round")
    async def start_round(self, merchant: str, dispute: str) -> Ran:
        self.calls.append(("start_round", dispute))
        if self.gate is not None:
            await self.gate.wait()
        result: Ran = self._next(self.starts)
        return result

    @activity.defn(name="resume_round")
    async def resume_round(self, merchant: str, thread_id: str, decision: Decide) -> Ran:
        self.calls.append(("resume_round", thread_id, decision.action, decision.by))
        result: Ran = self._next(self.resumes)
        return result

    @activity.defn(name="settle")
    async def settle(self, merchant: str, dispute: str) -> Ran:
        self.calls.append(("settle", dispute))
        result: Ran = self._next(self.settles)
        return result

    @activity.defn(name="check")
    async def check(self, merchant: str, dispute: str) -> Checked:
        """An outcome (or none) is round 1's; a Checked is as given."""
        self.calls.append(("check", dispute))
        result = self._next(self.checks)
        return result if isinstance(result, Checked) else Checked(1, result)

    @activity.defn(name="remind")
    async def remind(self, merchant: str, dispute: str, thread_id: str, hours: int) -> None:
        self.calls.append(("remind", thread_id, hours))

    @activity.defn(name="forget")
    async def forget(self, merchant: str, dispute: str) -> None:
        self.calls.append(("forget", dispute))

    def all(self) -> list[Callable[..., Any]]:
        return [
            self.poll,
            self.start_round,
            self.resume_round,
            self.settle,
            self.check,
            self.remind,
            self.forget,
        ]

    def called(self, name: str) -> list[tuple[Any, ...]]:
        return [call for call in self.calls if call[0] == name]


async def deadline(env: WorkflowEnvironment, days: float = 3) -> str:
    return (await env.get_current_time() + timedelta(days=days)).isoformat()


def awaiting(run: int, due: str) -> Ran:
    return Ran(f"{MERCHANT}:dp_0001:run-{run}", "awaiting_approval", deadline=due)


def ran(
    run: int, status: str, outcome: str | None = None, pending: bool = False, round_: int = 1
) -> Ran:
    return Ran(f"{MERCHANT}:dp_0001:run-{run}", status, outcome, pending=pending, round=round_)


@dataclass
class Running:
    handle: WorkflowHandle[Any, str]
    client: Client

    async def phase(self, wanted: str) -> State:
        """Waits until the workflow is in the phase (no time is skipped meanwhile)."""
        for _ in range(200):
            state = await self.handle.query(STATE, result_type=State)
            if state.phase == wanted:
                return state
            await asyncio.sleep(0.05)
        raise AssertionError(f"never {wanted}; last {state}")

    async def decide(self, action: str, by: str = "ana") -> Ran:
        return await self.handle.execute_update(DECIDE, Decide(action, by), result_type=Ran)


async def dispute(env: WorkflowEnvironment, steps: Steps) -> AsyncIterator[Running]:
    queue = f"test-{uuid.uuid4()}"
    async with Worker(
        env.client,
        task_queue=queue,
        workflows=[IntakeWorkflow, DisputeWorkflow],
        activities=steps.all(),
    ):
        handle = await env.client.start_workflow(
            DisputeWorkflow.run,
            DisputeInput(MERCHANT, "dp_0001"),
            id=f"dispute-{uuid.uuid4()}",
            task_queue=queue,
        )
        yield Running(handle, env.client)


async def test_one_round_to_submission_and_the_issuers_decision(env: WorkflowEnvironment) -> None:
    due = await deadline(env)
    steps = Steps(starts=[awaiting(1, due)], resumes=[ran(1, "submitted")], checks=[None, "won"])
    async for running in dispute(env, steps):
        state = await running.phase("awaiting_decision")
        assert (state.thread_id, state.deadline) == (f"{MERCHANT}:dp_0001:run-1", due)
        assert (await running.decide("approve")).status == "submitted"
        result = await running.handle.result()
    assert result == f"{MERCHANT}:dp_0001:run-1: submitted; the issuer decided: won"
    assert steps.called("resume_round") == [
        ("resume_round", f"{MERCHANT}:dp_0001:run-1", "approve", "ana")
    ]
    assert len(steps.called("check")) == 2  # checked again a minute later


async def test_an_issuer_that_decided_at_once_closes_the_dispute(env: WorkflowEnvironment) -> None:
    due = await deadline(env)
    steps = Steps(starts=[awaiting(1, due)], resumes=[ran(1, "submitted", "lost")], checks=["lost"])
    async for running in dispute(env, steps):
        await running.phase("awaiting_decision")
        await running.decide("approve")
        result = await running.handle.result()
    assert result.endswith("submitted; the issuer decided: lost")
    assert len(steps.called("check")) == 1  # whether the processor reopened it


async def test_a_drop_starts_a_new_run(env: WorkflowEnvironment) -> None:
    due = await deadline(env)
    steps = Steps(
        starts=[awaiting(1, due), awaiting(2, due)],
        resumes=[ran(1, "dropped"), ran(2, "accepted", "lost")],
    )
    async for running in dispute(env, steps):
        await running.phase("awaiting_decision")
        await running.decide("drop")
        state = await running.phase("awaiting_decision")
        assert state.thread_id == f"{MERCHANT}:dp_0001:run-2"
        await running.decide("accept")
        result = await running.handle.result()
    assert result == f"{MERCHANT}:dp_0001:run-2: accepted"
    assert len(steps.called("start_round")) == 2


async def test_fight_returns_to_approval_on_the_same_run(env: WorkflowEnvironment) -> None:
    due = await deadline(env)
    steps = Steps(
        starts=[awaiting(1, due)],
        resumes=[awaiting(1, due), ran(1, "submitted", "won")],
        checks=["won"],
    )
    async for running in dispute(env, steps):
        await running.phase("awaiting_decision")
        assert (await running.decide("fight")).status == "awaiting_approval"
        await running.phase("awaiting_decision")
        await running.decide("approve")
        assert (await running.handle.result()).endswith("won")
    assert len(steps.called("start_round")) == 1


async def test_accepted_by_policy_closes_at_once(env: WorkflowEnvironment) -> None:
    steps = Steps(starts=[ran(1, "accepted", "lost")])
    async for running in dispute(env, steps):
        assert await running.handle.result() == f"{MERCHANT}:dp_0001:run-1: accepted"
    assert steps.called("resume_round") == []


async def test_the_deadline_passing_expires_the_run(env: WorkflowEnvironment) -> None:
    due = await deadline(env, days=2)
    steps = Steps(starts=[awaiting(1, due)], settles=[ran(1, "expired")])
    async for running in dispute(env, steps):
        result = await running.handle.result()  # two days skipped
    assert result == f"{MERCHANT}:dp_0001:run-1: expired"
    assert steps.called("settle") == [("settle", "dp_0001")]
    assert datetime.fromisoformat(due) <= await env.get_current_time()


async def test_a_refused_decision_leaves_the_run_awaiting_approval(
    env: WorkflowEnvironment,
) -> None:
    due = await deadline(env)
    steps = Steps(
        starts=[awaiting(1, due)],
        resumes=[refused("no_draft", "there is no draft"), ran(1, "accepted", "lost")],
    )
    async for running in dispute(env, steps):
        await running.phase("awaiting_decision")
        with pytest.raises(WorkflowUpdateFailedError) as failed:
            await running.decide("approve")
        cause = failed.value.cause
        assert isinstance(cause, ApplicationError)
        assert (cause.type, cause.message, cause.details) == (
            REFUSED,
            "there is no draft",
            ("no_draft",),
        )
        await running.phase("awaiting_decision")
        await running.decide("accept")
        assert (await running.handle.result()).endswith("accepted")


async def test_a_decision_sent_as_the_round_reaches_approval_waits_for_it(
    env: WorkflowEnvironment,
) -> None:
    due = await deadline(env)
    gate = asyncio.Event()
    steps = Steps(starts=[awaiting(1, due)], resumes=[ran(1, "accepted", "lost")], gate=gate)
    async for running in dispute(env, steps):
        await running.phase("starting")
        decided = asyncio.create_task(running.decide("accept"))
        await asyncio.sleep(0.5)  # the update is waiting in the workflow
        gate.set()
        assert (await decided).status == "accepted"
        assert (await running.handle.result()).endswith("accepted")


async def test_a_decision_when_none_is_awaited_is_refused(env: WorkflowEnvironment) -> None:
    steps = Steps(starts=[ran(1, "submitted")], checks=[None] * 100)
    async for running in dispute(env, steps):
        await running.phase("awaiting_issuer")
        with pytest.raises(WorkflowUpdateFailedError) as failed:
            await running.decide("approve")
        cause = failed.value.cause
        assert isinstance(cause, ApplicationError)
        assert (cause.type, cause.details) == (REFUSED, ("not_awaiting",))
        await running.handle.terminate()
    assert steps.called("resume_round") == []


async def test_a_retried_start_runs_the_round(env: WorkflowEnvironment) -> None:
    due = await deadline(env)
    steps = Steps(
        starts=[RuntimeError("the gateway is down"), awaiting(1, due)],
        resumes=[ran(1, "submitted", "won")],
        checks=["won"],
    )
    async for running in dispute(env, steps):
        await env.sleep(timedelta(seconds=31))  # the retry's wait, skipped
        await running.phase("awaiting_decision")
        await running.decide("approve")
        assert (await running.handle.result()).endswith("won")
    assert len(steps.called("start_round")) == 2


async def test_a_run_still_going_is_settled_before_a_new_one(env: WorkflowEnvironment) -> None:
    due = await deadline(env)
    steps = Steps(
        starts=[refused("running", "run-1 is running"), ran(2, "accepted", "lost")],
    )
    async for running in dispute(env, steps):
        result = await running.handle.result()  # the wait for settling skipped
    assert result == f"{MERCHANT}:dp_0001:run-2: accepted"
    assert len(steps.called("start_round")) == 2
    assert due  # unused deadline: the run never awaited approval


async def test_a_dispute_that_isnt_open_closes_its_workflow(env: WorkflowEnvironment) -> None:
    steps = Steps(starts=[refused("not_open", "dp_0001 is won")])
    async for running in dispute(env, steps):
        assert await running.handle.result() == "not started: dp_0001 is won"


async def test_a_resume_that_stops_is_settled_against_the_processor(
    env: WorkflowEnvironment,
) -> None:
    due = await deadline(env)
    steps = Steps(
        starts=[awaiting(1, due)],
        resumes=[RuntimeError("the processor didn't answer")],
        settles=[ran(1, "failed", pending=True), ran(1, "submitted")],
        checks=["won"],
    )
    async for running in dispute(env, steps):
        await running.phase("awaiting_decision")
        with pytest.raises(WorkflowUpdateFailedError):
            await running.decide("approve")
        result = await running.handle.result()
    assert result == f"{MERCHANT}:dp_0001:run-1: submitted; the issuer decided: won"
    assert len(steps.called("resume_round")) == 1  # not retried
    assert len(steps.called("settle")) == 2


async def test_a_resume_that_never_reached_the_processor_starts_a_new_run(
    env: WorkflowEnvironment,
) -> None:
    due = await deadline(env)
    steps = Steps(
        starts=[awaiting(1, due), awaiting(2, due)],
        resumes=[RuntimeError("the worker stopped"), ran(2, "submitted", "won")],
        settles=[ran(1, "failed")],
        checks=["won"],
    )
    async for running in dispute(env, steps):
        await running.phase("awaiting_decision")
        with pytest.raises(WorkflowUpdateFailedError):
            await running.decide("approve")
        await running.phase("settling")
        await env.sleep(SETTLE_WAIT + timedelta(minutes=1))  # until run-1 can be settled
        state = await running.phase("awaiting_decision")
        assert state.thread_id == f"{MERCHANT}:dp_0001:run-2"
        await running.decide("approve")
        assert (await running.handle.result()).endswith("won")


async def test_reminders_come_72_24_and_4_hours_before_the_deadline(
    env: WorkflowEnvironment,
) -> None:
    due = await deadline(env, days=3.5)
    steps = Steps(starts=[awaiting(1, due)], settles=[ran(1, "expired")])
    async for running in dispute(env, steps):
        state = await running.phase("awaiting_decision")
        assert state.reminder_hours == 72
        assert state.reminder == (datetime.fromisoformat(due) - timedelta(hours=72)).isoformat()
        result = await running.handle.result()  # three and a half days skipped
    assert result == f"{MERCHANT}:dp_0001:run-1: expired"
    run_1 = f"{MERCHANT}:dp_0001:run-1"
    assert steps.called("remind") == [("remind", run_1, h) for h in (72, 24, 4)]
    assert [c[0] for c in steps.calls][-3:] == ["remind", "settle", "forget"]


async def test_only_the_reminders_still_ahead_come(env: WorkflowEnvironment) -> None:
    due = await deadline(env, days=0.5)  # 12 hours
    steps = Steps(starts=[awaiting(1, due)], resumes=[ran(1, "accepted", "lost")])
    async for running in dispute(env, steps):
        assert (await running.phase("awaiting_decision")).reminder_hours == 4
        await env.sleep(timedelta(hours=9))  # past the 4 hours' reminder
        state = await running.phase("awaiting_decision")
        assert (state.reminder, state.reminder_hours) == (None, None)
        await running.decide("accept")
        assert (await running.handle.result()).endswith("accepted")
    assert [c[2] for c in steps.called("remind")] == [4]


async def test_a_loss_the_processor_reopens_gets_a_second_round(
    env: WorkflowEnvironment,
) -> None:
    due = await deadline(env)
    second = Ran(f"{MERCHANT}:dp_0001:run-2", "awaiting_approval", deadline=due, round=2)
    steps = Steps(
        starts=[awaiting(1, due), second],
        resumes=[ran(1, "submitted"), ran(2, "submitted", round_=2)],
        checks=[Checked(2), Checked(2, "won")],
    )
    async for running in dispute(env, steps):
        await running.phase("awaiting_decision")
        await running.decide("approve")
        state = await running.phase("awaiting_decision")  # the next round's run
        assert state.thread_id == f"{MERCHANT}:dp_0001:run-2"
        await running.decide("approve")
        result = await running.handle.result()
    assert result == f"{MERCHANT}:dp_0001:run-2: submitted; the issuer decided: won"
    assert len(steps.called("start_round")) == 2
    assert steps.called("forget") == [("forget", "dp_0001")]  # once, when it closed


@pytest.mark.parametrize(
    ("start", "forgotten"),
    [
        (ran(1, "accepted", "lost"), True),  # accepted by policy
        (refused("not_open", "dp_0001 is won"), True),
        (refused("deadline_passed", "the deadline has passed"), True),
        (ran(1, "failed"), False),  # the round ended without a draft; the dispute is open
        (ApplicationError("over budget", type="ModelRefused", non_retryable=True), False),
    ],
)
async def test_checkpoints_are_deleted_only_when_the_dispute_is_closed(
    env: WorkflowEnvironment, start: Answer, forgotten: bool
) -> None:
    steps = Steps(starts=[start])
    async for running in dispute(env, steps):
        await running.handle.result()
    assert bool(steps.called("forget")) is forgotten


async def test_a_start_over_the_daily_budget_waits_for_the_next_day(
    env: WorkflowEnvironment,
) -> None:
    due = await deadline(env)
    steps = Steps(starts=[over("daily", due), refused("not_open", "dp_0001 is won")])
    async for running in dispute(env, steps):
        state = await running.phase("waiting_limit")
        assert state.detail == f"{MERCHANT}'s daily budget"
        retry = datetime.fromisoformat(state.retry_at or "")
        assert (retry.hour, retry.minute) == (0, 1)
        assert timedelta(0) < retry - await env.get_current_time() <= timedelta(days=1, minutes=1)
        result = await running.handle.result()  # time skips to the retry
    assert result == "not started: dp_0001 is won"
    assert len(steps.called("start_round")) == 2
    assert await env.get_current_time() >= retry


async def test_a_start_over_the_rate_limit_tries_again_a_minute_later(
    env: WorkflowEnvironment,
) -> None:
    due = await deadline(env)
    steps = Steps(starts=[over("rate", due), refused("not_open", "dp_0001 is won")])
    async for running in dispute(env, steps):
        state = await running.phase("waiting_limit")
        retry = datetime.fromisoformat(state.retry_at or "")
        assert timedelta(0) < retry - await env.get_current_time() <= timedelta(minutes=1)
        result = await running.handle.result()
    assert result == "not started: dp_0001 is won"
    assert len(steps.called("start_round")) == 2


async def test_a_start_over_the_disputes_budget_closes_the_workflow(
    env: WorkflowEnvironment,
) -> None:
    due = await deadline(env)
    steps = Steps(starts=[over("dispute", due)])
    async for running in dispute(env, steps):
        result = await running.handle.result()
    assert result == "not started: budget_exceeded: over the dispute limit"
    assert steps.called("forget") == []  # the dispute is still open at the processor


async def test_a_deadline_before_the_budget_clears_ends_the_wait_and_the_dispute(
    env: WorkflowEnvironment,
) -> None:
    now = await env.get_current_time()
    midnight = datetime(now.year, now.month, now.day, tzinfo=UTC) + timedelta(days=1)
    due = (now + (midnight - now) / 2).isoformat()  # before the daily budget clears
    steps = Steps(starts=[over("daily", due), refused("deadline_passed", "the deadline passed")])
    async for running in dispute(env, steps):
        state = await running.phase("waiting_limit")
        assert state.retry_at == (datetime.fromisoformat(due) + timedelta(seconds=1)).isoformat()
        result = await running.handle.result()
    assert result == "not started: the deadline passed"
    assert steps.called("forget") == [("forget", "dp_0001")]


# Last: the dispute workflows intake starts here have no worker, and while they wait, the test
# server can't skip time for the tests after them.
async def test_intake_starts_a_workflow_per_new_dispute_never_two_at_once(
    env: WorkflowEnvironment,
) -> None:
    merchant = f"m-{uuid.uuid4().hex[:8]}"
    due = await deadline(env)
    steps = Steps(
        polls=[["dp_0001", "dp_0002"], [], ["dp_0001"]],
        starts=[awaiting(1, due), awaiting(1, due)],
    )
    queue = f"test-{uuid.uuid4()}"
    async with Worker(
        env.client,
        task_queue=queue,
        workflows=[IntakeWorkflow, DisputeWorkflow],
        activities=steps.all(),
    ):
        counts = [
            await env.client.execute_workflow(
                IntakeWorkflow.run, merchant, id=f"intake-{uuid.uuid4()}", task_queue=queue
            )
            for _ in range(3)
        ]
        for dispute in ("dp_0001", "dp_0002"):
            handle = env.client.get_workflow_handle(dispute_id(merchant, dispute))
            await Running(handle, env.client).phase("awaiting_decision")
            await handle.terminate()
    assert counts == [2, 0, 1]  # the third found dp_0001 again, with its workflow running
    assert sorted(c[1] for c in steps.called("start_round")) == ["dp_0001", "dp_0002"]
