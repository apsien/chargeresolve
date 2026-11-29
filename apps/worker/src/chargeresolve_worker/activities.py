"""Activities: the workflows' steps that touch the database and the merchant's systems, each
the same function the command line calls (chargeresolve_agents). A refusal (RoundRefused, or
a tool refused) isn't retried; a system that is down is, by the workflow's retry policy."""

import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from temporalio import activity
from temporalio.exceptions import ApplicationError

import chargeresolve_telemetry as telemetry
from chargeresolve_adapters.mcp import ToolRefused
from chargeresolve_agents import intake
from chargeresolve_agents.rounds import CALLS_PROCESSOR, RoundRefused, RunView
from chargeresolve_agents.wiring import Wired
from chargeresolve_agents.workflow import MODEL_REFUSED, REFUSED, Checked, Decide, Ran
from chargeresolve_domain.errors import ModelRefused
from chargeresolve_worker import metrics

log = logging.getLogger(__name__)
# Reminders sent while a run awaits approval, by merchant and hours before the deadline
# (chargeresolve_reminders_total in Prometheus); the worker's other metrics are in metrics.py.
REMINDERS = telemetry.METER.create_counter(
    "chargeresolve.reminders", description="Reminders that a run awaits approval"
)


class DisputeActivities:
    """The activities for each merchant the worker serves, wired once at its start."""

    def __init__(self, merchants: Mapping[str, Wired]):
        self._merchants = merchants

    @activity.defn(name="poll")
    async def poll(self, merchant: str) -> list[str]:
        """The merchant's new disputes, recorded (the command line's `poll`)."""
        w = self._merchants[merchant]
        polled = await intake.poll(w.engine, w.systems.processor, merchant, w.processor)
        log.info("Polled %s for %s: %d new", w.processor, merchant, len(polled.new))
        return [d["dispute_id"] for d in polled.new]

    @activity.defn(name="start_round")
    async def start_round(self, merchant: str, dispute_id: str) -> Ran:
        """A new run to approval, or the policy's decision; a run already awaiting approval
        (started from the command line) is taken as it is."""
        w = self._merchants[merchant]
        rounds = w.rounds
        with _refusals():
            try:
                view = await rounds.start_round(dispute_id)
            except RoundRefused as exc:
                thread_id = await rounds.awaiting(dispute_id)
                if exc.code != "awaiting_approval" or thread_id is None:
                    raise
                view = await rounds.view(thread_id)
            except ModelRefused as exc:  # with the deadline, for a workflow that waits
                metrics.round_refused(merchant)
                raise _model_refused(exc, await _deadline(w, dispute_id)) from exc
        metrics.round_started(merchant, view)
        return _ran(view)

    @activity.defn(name="resume_round")
    async def resume_round(self, merchant: str, thread_id: str, decision: Decide) -> Ran:
        rounds = self._merchants[merchant].rounds
        with _refusals():
            view = await rounds.resume_round(
                thread_id,
                decision.action,  # type: ignore[arg-type]
                decision.fields,
                by=decision.by,
                reason=decision.reason,
            )
        metrics.decided(merchant, decision.action)
        return _ran(view)

    @activity.defn(name="settle")
    async def settle(self, merchant: str, dispute_id: str) -> Ran:
        """Settles the dispute's unfinished runs against the processor: one past its
        deadline expires, one that stopped part way is resolved. Returns the latest run;
        pending while its fate can't be known yet."""
        w = self._merchants[merchant]
        with _refusals():
            dispute = await w.systems.processor.call("get_dispute", {"dispute_id": dispute_id})
            changes = await w.rounds.settle(dispute)
            for change in changes:
                log.info("Settled %s", change)
            metrics.settled(merchant, changes)
            run = await w.rounds.latest(dispute_id)
        assert run is not None  # the workflow settles only a dispute it ran
        calls = [
            d for d in await w.rounds.decisions(run.thread_id) if d.decision in CALLS_PROCESSOR
        ]
        unanswered = bool(calls) and calls[-1].answer is None
        pending = run.status == "running" or (run.status == "failed" and unanswered)
        return Ran(run.thread_id, run.status, run.outcome, pending=pending)

    @activity.defn(name="check")
    async def check(self, merchant: str, dispute_id: str) -> Checked:
        """The dispute's round at the processor, and the issuer's decision on it once made,
        recorded (an earlier round's as lost)."""
        w = self._merchants[merchant]
        with _refusals():
            dispute = await w.systems.processor.call("get_dispute", {"dispute_id": dispute_id})
        outcome = await w.rounds.record_outcome(dispute)
        return Checked(int(dispute.get("round", 1)), outcome)

    @activity.defn(name="remind")
    async def remind(self, merchant: str, dispute_id: str, thread_id: str, hours: int) -> None:
        """A reminder that the run awaits approval, `hours` before the deadline: a log line
        and a metric (the console's queue and the DeadlineNear alert show it too)."""
        log.warning(
            "Reminder: %s awaits approval; %s's deadline is in %d hours",
            thread_id,
            dispute_id,
            hours,
        )
        REMINDERS.add(1, {"tenant": merchant, "hours_before": str(hours)})

    @activity.defn(name="forget")
    async def forget(self, merchant: str, dispute_id: str) -> None:
        """Deletes the closed dispute's checkpoints; its runs and decisions stay."""
        runs = await self._merchants[merchant].rounds.forget(dispute_id)
        log.info("Deleted the checkpoints of %s (runs: %d)", dispute_id, runs)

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


@contextmanager
def _refusals() -> Iterator[None]:
    """Refusals as errors the workflow doesn't retry: a round refused carries its code."""
    try:
        yield
    except RoundRefused as exc:
        raise ApplicationError(exc.message, exc.code, type=REFUSED, non_retryable=True) from exc
    except ToolRefused as exc:
        raise ApplicationError(exc.message, exc.code, type=REFUSED, non_retryable=True) from exc
    except ModelRefused as exc:  # over a budget or a rate: the run stopped, nothing sent
        raise _model_refused(exc, None) from exc


def _model_refused(exc: ModelRefused, deadline: str | None) -> ApplicationError:
    """A model call refused for a limit, as an error the workflow doesn't retry; its details
    are the kind, the limit, and the dispute's deadline (workflow.MODEL_REFUSED)."""
    message = f"{exc.kind.replace('_', ' ')}: {exc.message}"
    return ApplicationError(
        message, exc.kind, exc.limit, deadline, type=MODEL_REFUSED, non_retryable=True
    )


async def _deadline(w: Wired, dispute_id: str) -> str | None:
    """The dispute's deadline, for a workflow waiting out a limit; none if it can't be read."""
    try:
        dispute = await w.systems.processor.call("get_dispute", {"dispute_id": dispute_id})
        return str(dispute["evidence_due_by"])
    except Exception:
        log.warning("Couldn't read %s's deadline", dispute_id, exc_info=True)
        return None


def _ran(view: RunView) -> Ran:
    dispute = view.state.get("dispute") or {}
    return Ran(
        view.thread_id,
        view.status,
        view.outcome,
        dispute.get("evidence_due_by"),
        list(view.warnings),
        round=view.round,
    )
