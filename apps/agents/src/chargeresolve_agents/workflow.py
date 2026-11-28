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


@dataclass(frozen=True)
class State:
    """What the workflow is doing: starting, awaiting_decision, deciding, settling,
    awaiting_issuer, or closed; the run; and a line saying why."""

    phase: str
    thread_id: str | None = None
    deadline: str | None = None
    detail: str = ""
