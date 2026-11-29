"""What the command line and the worker share about the workflows (DESIGN.md sections 2.4,
6.3): the task queue, the workflows' names and ids, and what passes between a dispute's
workflow, its activities, and the command line. The workflows themselves are in
apps/worker."""

from dataclasses import dataclass, field
from typing import Any

TASK_QUEUE = "chargeresolve"
INTAKE_WORKFLOW = "intake"
DISPUTE_WORKFLOW = "dispute"
DECIDE = "decide"  # the update that carries the analyst's decision
STATE = "state"  # the query for the workflow's state
REFUSED = "RoundRefused"  # an activity's or the update's error type: a round refused
# An activity's error type: the gateway refused a model call for a limit. Its details: the
# kind (budget_exceeded, rate_limited), the limit (daily, monthly, dispute, rate), and the
# dispute's deadline (ISO 8601), when known.
MODEL_REFUSED = "ModelRefused"


def intake_id(merchant: str) -> str:
    """The merchant's intake schedule, and the workflow each of its runs starts."""
    return f"intake:{merchant}"


def dispute_id(merchant: str, dispute: str) -> str:
    """The dispute's workflow: named by the dispute, so it can never get two."""
    return f"dispute:{merchant}:{dispute}"


@dataclass(frozen=True)
class DisputeInput:
    merchant: str
    dispute_id: str


@dataclass(frozen=True)
class Decide:
    """The analyst's decision on the run awaiting approval, as `chargeresolve decide` takes it."""

    action: str  # approve, edit, accept, fight, or drop
    by: str
    reason: str | None = None
    fields: dict[str, Any] | None = None


@dataclass(frozen=True)
class Ran:
    """Where a round got to: the run, its status, and the issuer's outcome once known."""

    thread_id: str
    status: str
    outcome: str | None = None
    deadline: str | None = None  # the dispute's, ISO 8601
    warnings: list[str] = field(default_factory=list)  # an edit's
    pending: bool = False  # settling: the run's fate can't be known yet
    round: int = 1


@dataclass(frozen=True)
class Checked:
    """The dispute at the processor after a submission: its round (higher than the
    submitted one when the processor reopened it after a loss), and the issuer's decision
    on the current round once made."""

    round: int
    outcome: str | None = None


@dataclass(frozen=True)
class State:
    """What the workflow is doing: starting, awaiting_decision, deciding, settling,
    awaiting_issuer, waiting_limit, or closed; the run; a line saying why; while a decision
    is awaited, the next reminder (ISO 8601) and how many hours before the deadline it is;
    and while it waits out a limit (`detail` names it), when it tries again (ISO 8601)."""

    phase: str
    thread_id: str | None = None
    deadline: str | None = None
    detail: str = ""
    reminder: str | None = None
    reminder_hours: int | None = None
    retry_at: str | None = None
