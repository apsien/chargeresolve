"""Deciding on a dispute's run awaiting approval, for the command line and the console's API
alike (DESIGN.md section 6.5), so the two can't decide differently.

When the dispute has a running workflow (the worker), the decision goes to it as its `decide`
update, and the workflow resumes the round; otherwise the round is resumed directly. Either
way the round's own rules apply (rounds.resume_round): after the deadline only drop, approve
refused on an accept recommendation, and so on. A refusal is a RoundRefused with its code.
"""

import dataclasses
import socket
from datetime import datetime
from typing import Any

from temporalio.client import Client, WorkflowExecutionStatus, WorkflowHandle
from temporalio.client import WorkflowUpdateFailedError as UpdateFailed
from temporalio.exceptions import ApplicationError
from temporalio.service import RPCError, RPCStatusCode

from chargeresolve_agents.rounds import RoundRefused, RunView, deadline
from chargeresolve_agents.wiring import Wired
from chargeresolve_agents.workflow import DECIDE, REFUSED, Decide, Ran, dispute_id

Json = dict[str, Any]
ACTIONS = ("approve", "edit", "accept", "fight", "drop")


def offered(status: str, state: Json, now: datetime) -> list[str]:
    """The choices a run offers now (section 6.5), as resume_round allows them: none unless
    it awaits approval; after the deadline only drop; approve and edit with a draft, fight
    without one (an accept recommendation, or an incomplete round); accept and drop always."""
    if status != "awaiting_approval":
        return []
    dispute = state.get("dispute") or {}
    if "evidence_due_by" in dispute and now > deadline(dispute):
        return ["drop"]
    if state.get("draft"):
        return ["approve", "edit", "accept", "drop"]
    return ["accept", "fight", "drop"]


class WorkflowFailed(Exception):
    """The dispute's workflow couldn't resume the round, for a reason other than a refusal."""


async def temporal(address: str) -> Client | None:
    """A client of Temporal at `address`; none when Temporal isn't running."""
    host, _, port = address.rpartition(":")
    try:
        socket.create_connection((host, int(port)), timeout=0.2).close()
    except OSError:
        return None
    return await Client.connect(address)


async def running(client: Client, merchant: str, dispute: str) -> WorkflowHandle[Any, Any] | None:
    """The dispute's workflow, when it is running."""
    handle = client.get_workflow_handle(dispute_id(merchant, dispute))
    try:
        described = await handle.describe()
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            return None
        raise
    return handle if described.status == WorkflowExecutionStatus.RUNNING else None


def check_fields(w: Wired, fields: Json) -> None:
    """An edit's fields: each a field the processor's evidence has, as {text, sources}."""
    schema = w.systems.processor.pins["submit_evidence"]["inputSchema"]
    allowed = set(schema["$defs"]["Evidence"]["properties"])
    unknown = sorted(set(fields) - allowed)
    if unknown:
        raise RoundRefused(
            "unknown_field", f"Not evidence fields: {unknown}; they are {sorted(allowed)}"
        )
    for name, field in fields.items():
        if not isinstance(field, dict) or "text" not in field:
            raise RoundRefused("bad_field", f"{name}: needs {{'text': ..., 'sources': [...]}}")


async def decide(
    w: Wired,
    client: Client | None,
    merchant: str,
    dispute: str,
    action: str,
    fields: Json | None,
    by: str,
    reason: str | None,
) -> RunView:
    """The analyst's decision on the dispute's run awaiting approval; returns the run as it
    then stands. `client` is Temporal's (none: resume directly)."""
    if action not in ACTIONS:
        raise RoundRefused("unknown_action", f"{action!r}: one of {', '.join(ACTIONS)}")
    thread_id = await w.rounds.awaiting(dispute)
    if thread_id is None:
        latest = await w.rounds.latest(dispute)
        if latest is not None and latest.status in ("submitted", "accepted"):
            raise RoundRefused(
                "not_awaiting",
                f"{dispute}: already {latest.status} ({latest.thread_id}, {latest.outcome})",
            )
        raise RoundRefused("not_awaiting", f"{dispute}: no run awaiting approval")
    if action == "edit":
        if not fields:
            raise RoundRefused("no_fields", "an edit needs the fields it changes")
        check_fields(w, fields)
    handle = await running(client, merchant, dispute) if client is not None else None
    if handle is None:
        return await w.rounds.resume_round(
            thread_id,
            action,  # type: ignore[arg-type]
            fields,
            by=by,
            reason=reason,
        )
    try:
        ran = await handle.execute_update(
            DECIDE, Decide(action, by, reason, fields), result_type=Ran
        )
    except UpdateFailed as exc:
        cause = exc.cause
        if isinstance(cause, ApplicationError) and cause.type == REFUSED and cause.details:
            raise RoundRefused(str(cause.details[0]), cause.message) from None
        raise WorkflowFailed(f"{handle.id}: {getattr(cause, 'message', None) or cause}") from None
    warnings = tuple(ran.warnings)
    if ran.status in ("awaiting_approval", "failed"):  # the draft, or why it failed
        return dataclasses.replace(await w.rounds.view(ran.thread_id), warnings=warnings)
    # Finished: the closing workflow may have deleted its checkpoints already.
    number = int(ran.thread_id.rsplit("-", 1)[1])  # <merchant>:<dispute>:run-<n>
    view = RunView(dispute, ran.thread_id, ran.round, number, ran.status, {}, ran.outcome)
    return dataclasses.replace(view, warnings=warnings)
