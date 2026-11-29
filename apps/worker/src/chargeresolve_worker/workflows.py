"""Workflows (DESIGN.md sections 2.4, 6.2, 6.3). Workflow code is deterministic: it waits,
decides, and calls activities (activities.py), which do everything that touches the
database or other systems.

IntakeWorkflow, run by each merchant's schedule: polls the processor, and starts a
DisputeWorkflow for each new dispute.

DisputeWorkflow, one per dispute, from intake until it closes: runs a round to approval (or
to the policy's decision), waits for the analyst's decision (the update `decide`) with the
deadline as a timer and reminders before it, resumes the round, and after a submission checks
the processor until the issuer decides. A loss the processor reopens for another response
starts the next round. A drop starts a new run. A resume that stops part way is settled
against the processor once the run counts as unfinished: it then waits for the issuer (the
submission reached the processor) or starts a new run (it didn't). A start refused for a
limit that clears with time (the merchant's daily or monthly budget, or its rate) waits until
it clears, or until the deadline, then tries again. When the dispute closes (decided,
accepted, or expired), its checkpoints are deleted (DESIGN.md section 10.4).
"""

from contextlib import suppress
from datetime import UTC, datetime, timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, WorkflowAlreadyStartedError

with workflow.unsafe.imports_passed_through():
    from chargeresolve_agents.workflow import (
        DECIDE,
        DISPUTE_WORKFLOW,
        INTAKE_WORKFLOW,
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

# A round runs its agents for a few minutes; a worker that stops part way is noticed when
# this passes, and the round is tried again.
ROUND_TIMEOUT = timedelta(minutes=20)
# Starting a round while a system is down: tried three times. A refusal isn't retried.
ROUND_RETRY = RetryPolicy(
    initial_interval=timedelta(seconds=30),
    maximum_interval=timedelta(minutes=5),
    maximum_attempts=3,
)
# Resuming isn't retried: the decision is recorded first, so a resume that stops is settled.
ONCE = RetryPolicy(maximum_attempts=1)
STEP_TIMEOUT = timedelta(minutes=1)
STEP_RETRY = RetryPolicy(maximum_interval=timedelta(minutes=1), maximum_attempts=5)
# A run counts as unfinished 15 minutes after its last step (rounds.STALE): a minute more.
SETTLE_WAIT = timedelta(minutes=16)
ISSUER_CHECK = timedelta(minutes=1)  # weeks of waiting in operation; every minute locally
REMINDERS = (72, 24, 4)  # hours before the deadline, while a run awaits approval
# A start refused for these: the dispute is closed at the processor.
CLOSED = ("not_open", "deadline_passed")
# The limits a start refused for waits out, by name; the budget per dispute doesn't clear.
LIMITS = {"daily": "daily budget", "monthly": "monthly budget", "rate": "rate limit"}
RATE_WAIT = timedelta(minutes=1)


@workflow.defn(name=INTAKE_WORKFLOW)
class IntakeWorkflow:
    """The merchant's new disputes, each given its workflow. Returns how many were new."""

    @workflow.run
    async def run(self, merchant: str) -> int:
        new: list[str] = await workflow.execute_activity(
            "poll", merchant, start_to_close_timeout=STEP_TIMEOUT, retry_policy=STEP_RETRY
        )
        for dispute in new:
            # Never two at once; after `make seed` reuses its id, a closed one's id is free.
            with suppress(WorkflowAlreadyStartedError):
                await workflow.start_child_workflow(
                    DisputeWorkflow.run,
                    DisputeInput(merchant, dispute),
                    id=dispute_id(merchant, dispute),
                    parent_close_policy=workflow.ParentClosePolicy.ABANDON,
                )
        return len(new)


@workflow.defn(name=DISPUTE_WORKFLOW)
class DisputeWorkflow:
    """The dispute from intake until it closes; returns why it closed."""

    def __init__(self) -> None:
        self._input: DisputeInput | None = None
        self._state = State("starting")
        self._deciding = False
        self._resumed: Ran | None = None
        self._reminders: list[tuple[datetime, int]] = []  # still to come: when, hours before

    @workflow.query(name=STATE)
    def state(self) -> State:
        return self._state

    @workflow.update(name=DECIDE)
    async def decide(self, decision: Decide) -> Ran:
        """Resumes the run awaiting approval with the analyst's decision; a refusal leaves
        it awaiting approval. While a round is starting, waits for it: its run can await
        approval in the database a moment before the workflow has its result."""
        with suppress(TimeoutError):
            await workflow.wait_condition(
                lambda: self._state.phase != "starting", timeout=STEP_TIMEOUT
            )
        self._awaiting(decision)
        assert self._input is not None and self._state.thread_id is not None
        self._deciding = True
        self._set("deciding", f"{decision.action} by {decision.by}")
        try:
            resumed: Ran = await workflow.execute_activity(
                "resume_round",
                args=[self._input.merchant, self._state.thread_id, decision],
                start_to_close_timeout=ROUND_TIMEOUT,
                retry_policy=ONCE,
                result_type=Ran,
            )
        except ActivityError as exc:
            if _refusal(exc) is not None:
                self._set("awaiting_decision")
                raise ApplicationError(_message(exc), _refusal(exc), type=REFUSED) from None
            self._resumed = Ran(self._state.thread_id, "failed")
            raise ApplicationError(f"the round stopped: {_message(exc)}") from None
        finally:
            self._deciding = False
        self._resumed = resumed
        return resumed

    @decide.validator
    def _decidable(self, decision: Decide) -> None:
        if self._state.phase != "starting":
            self._awaiting(decision)

    def _awaiting(self, decision: Decide) -> None:
        if self._state.phase != "awaiting_decision":
            raise ApplicationError(
                f"no run awaiting approval ({self._state.phase})", "not_awaiting", type=REFUSED
            )

    @workflow.run
    async def run(self, request: DisputeInput) -> str:
        self._input = request
        while True:
            self._set("starting", thread_id=None, deadline=None)
            try:
                ran: Ran = await workflow.execute_activity(
                    "start_round",
                    args=[request.merchant, request.dispute_id],
                    start_to_close_timeout=ROUND_TIMEOUT,
                    retry_policy=ROUND_RETRY,
                    result_type=Ran,
                )
            except ActivityError as exc:
                if _refusal(exc) in ("running", "fate_unknown"):  # settled after a wait
                    self._set("settling", _message(exc))
                    await workflow.sleep(SETTLE_WAIT)
                    continue
                waiting = _limit(exc, workflow.now())
                if waiting is not None:  # tried again once it clears, or at the deadline
                    name, until = waiting
                    self._set("waiting_limit", f"{request.merchant}'s {name}", retry_at=until)
                    await workflow.sleep(max(until - workflow.now(), timedelta(seconds=1)))
                    continue
                closed = _refusal(exc) in CLOSED
                return await self._close(f"not started: {_message(exc)}", forget=closed)
            self._set("starting", thread_id=ran.thread_id, deadline=ran.deadline)
            if ran.status == "failed":  # the round ended without reaching approval
                return await self._close(f"{ran.thread_id}: the round ended without a draft")
            while ran.status == "awaiting_approval":
                ran = await self._decision(ran)
            if ran.status == "failed":
                ran = await self._settled(ran)
            if ran.status in ("dropped", "failed"):
                continue  # a new run of the round
            if ran.status == "submitted":
                checked = await self._issuer(ran)
                if checked.round > ran.round:
                    continue  # lost, and reopened by the processor: the next round
                why = f"{ran.thread_id}: submitted; the issuer decided: {checked.outcome}"
                return await self._close(why, forget=True)
            return await self._close(
                f"{ran.thread_id}: {ran.status}", forget=True
            )  # accepted, expired

    async def _decision(self, ran: Ran) -> Ran:
        """The analyst's decision on the run, with reminders before the deadline, or the
        deadline first: the run expires."""
        assert ran.deadline is not None
        deadline = datetime.fromisoformat(ran.deadline)
        # A second past the deadline, so the processor's clock agrees it has passed.
        end = deadline + timedelta(seconds=1)
        self._resumed = None
        self._reminders = [
            (deadline - timedelta(hours=hours), hours)
            for hours in REMINDERS
            if deadline - timedelta(hours=hours) > workflow.now()
        ]
        self._set("awaiting_decision", thread_id=ran.thread_id, deadline=ran.deadline)
        while self._resumed is None:
            due = self._reminders[0][0] if self._reminders else end
            left = due - workflow.now()
            try:
                if left <= timedelta(0):
                    raise TimeoutError
                await workflow.wait_condition(
                    lambda: self._deciding or self._resumed is not None, timeout=left
                )
            except TimeoutError:
                if self._reminders:
                    await self._remind(ran, self._reminders.pop(0)[1])
                    continue
                return await self._settle(ran.thread_id)
            await workflow.wait_condition(lambda: not self._deciding)
        self._reminders = []
        return self._resumed

    async def _remind(self, ran: Ran, hours: int) -> None:
        """A reminder that the run awaits approval, `hours` before the deadline; one that
        can't be sent is skipped."""
        assert self._input is not None
        with suppress(ActivityError):
            await workflow.execute_activity(
                "remind",
                args=[self._input.merchant, self._input.dispute_id, ran.thread_id, hours],
                start_to_close_timeout=STEP_TIMEOUT,
                retry_policy=STEP_RETRY,
            )
        self._set("awaiting_decision")

    async def _settled(self, ran: Ran) -> Ran:
        """A run that stopped part way, settled once it counts as unfinished."""
        self._set("settling", f"{ran.thread_id} stopped; settled when it counts as unfinished")
        while True:
            await workflow.sleep(SETTLE_WAIT)
            ran = await self._settle(ran.thread_id)
            if not ran.pending:
                return ran

    async def _settle(self, thread_id: str) -> Ran:
        assert self._input is not None
        try:
            settled: Ran = await workflow.execute_activity(
                "settle",
                args=[self._input.merchant, self._input.dispute_id],
                start_to_close_timeout=STEP_TIMEOUT,
                retry_policy=STEP_RETRY,
                result_type=Ran,
            )
        except ActivityError:  # the processor is down: tried again later
            return Ran(thread_id, "failed", pending=True)
        return settled

    async def _issuer(self, ran: Ran) -> Checked:
        """Checks the dispute at the processor until the issuer decides the run's round, or
        the processor reopens it for the next round."""
        assert self._input is not None
        self._set("awaiting_issuer", thread_id=ran.thread_id)
        while True:
            try:
                checked: Checked = await workflow.execute_activity(
                    "check",
                    args=[self._input.merchant, self._input.dispute_id],
                    start_to_close_timeout=STEP_TIMEOUT,
                    retry_policy=STEP_RETRY,
                    result_type=Checked,
                )
                if checked.outcome is not None or checked.round > ran.round:
                    return checked
            except ActivityError:
                pass
            await workflow.sleep(ISSUER_CHECK)

    def _set(
        self,
        phase: str,
        detail: str = "",
        retry_at: datetime | None = None,
        **changes: str | None,
    ) -> None:
        thread_id = changes.get("thread_id", self._state.thread_id)
        deadline = changes.get("deadline", self._state.deadline)
        reminder, hours = (None, None)
        if phase == "awaiting_decision" and self._reminders:
            at, hours = self._reminders[0]
            reminder = at.isoformat()
        retry = retry_at.isoformat() if retry_at is not None else None
        self._state = State(phase, thread_id, deadline, detail, reminder, hours, retry)

    async def _close(self, why: str, forget: bool = False) -> str:
        """Closes the workflow; with `forget`, the dispute is closed at the processor, and
        its checkpoints are deleted (a failure to is logged by the activity, and left)."""
        if forget:
            assert self._input is not None
            with suppress(ActivityError):
                await workflow.execute_activity(
                    "forget",
                    args=[self._input.merchant, self._input.dispute_id],
                    start_to_close_timeout=STEP_TIMEOUT,
                    retry_policy=STEP_RETRY,
                )
        self._set("closed", why)
        return why


def _refusal(exc: ActivityError) -> str | None:
    """The refusal's code, when the activity was refused (RoundRefused)."""
    cause = exc.cause
    if isinstance(cause, ApplicationError) and cause.type == REFUSED and cause.details:
        return str(cause.details[0])
    return None


def _limit(exc: ActivityError, now: datetime) -> tuple[str, datetime] | None:
    """For a start refused for a limit that clears with time: its name, and when to try
    again: when it clears (a minute past the next midnight UTC for the daily budget, past
    the next month's start for the monthly, a minute for the rate), or a second past the
    dispute's deadline if that comes first. None for any other refusal."""
    cause = exc.cause
    if not (isinstance(cause, ApplicationError) and cause.type == MODEL_REFUSED):
        return None
    details = [*cause.details, None, None, None]
    limit, deadline = details[1], details[2]
    if limit not in LIMITS:
        return None
    today = datetime(now.year, now.month, now.day, tzinfo=UTC)
    if limit == "daily":
        until = today + timedelta(days=1, minutes=1)
    elif limit == "monthly":
        first = datetime(now.year + now.month // 12, now.month % 12 + 1, 1, tzinfo=UTC)
        until = first + timedelta(minutes=1)
    else:
        until = now + RATE_WAIT
    if isinstance(deadline, str):
        until = min(until, datetime.fromisoformat(deadline) + timedelta(seconds=1))
    return LIMITS[limit], until


def _message(exc: ActivityError) -> str:
    cause = exc.cause
    return getattr(cause, "message", None) or str(cause)
