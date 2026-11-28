"""Running a dispute's round: start_round runs the graph to approval, resume_round carries
out the person's decision. The CLI calls only these two; in step 4 they become Temporal
activities.

Each start is a new run on its own checkpoint thread, `<merchant>:<dispute_id>:run-<n>`,
recorded in dispute_runs. The submission's idempotency key is `<dispute_id>:round-<n>`, so a
round is submitted once however many runs it takes; a dropped run never used its key.

Every decision is written to `decisions` before the processor is called, with its answer
empty, and the answer is filled in after. A run left unfinished (running with no step for 15
minutes, failed with an empty answer for 15 minutes, or awaiting approval past the deadline)
is settled: start_round settles the dispute's runs first, and the CLI's dispute list settles
the runs it shows.

The merchant's policy (libs/policy) acts without a person in two cases only: start_round
accepts a dispute whose `fight` it denies (below the minimum amount) before any agent runs;
and a round that reaches approval with a recommendation to fight, a draft the reviewer
passed, and the deadline ahead is approved by the policy when it allows `submit`. Such
decisions are recorded as decided by `policy:<rule>`.

One trace per round: start_round opens the round's span, and the graph state keeps its
trace context, so resume_round's span continues the same trace in another process.
"""

import dataclasses
import os
import re
import subprocess
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

import chargeresolve_telemetry as telemetry
from chargeresolve_adapters.mcp import ToolRefused
from chargeresolve_agents import graph
from chargeresolve_agents.chat_model import DISPUTE, NAMES
from chargeresolve_agents.tools import names as record_names
from chargeresolve_db.models import Decision, DisputeRun
from chargeresolve_pii.personal import mask
from chargeresolve_policy.facts import Dispute as PolicyDispute
from chargeresolve_policy.facts import facts as policy_facts
from chargeresolve_policy.rules import Policy, PolicyDecision, evaluate

Json = dict[str, Any]
Action = Literal["approve", "edit", "drop", "accept", "fight"]
CALLS_PROCESSOR = ("approve", "edit", "accept")
STALE = timedelta(minutes=15)  # a run with no step for this long, or a call with no answer


class RoundRefused(Exception):
    """The round can't start or be resumed: `code` says why."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


@dataclass(frozen=True)
class RunView:
    dispute_id: str
    thread_id: str
    round: int
    run: int
    status: str  # running, awaiting_approval, submitted, accepted, dropped, failed, expired
    state: Json  # the graph's state: dispute, evidence, draft, review, submission
    outcome: str | None = None
    warnings: tuple[str, ...] = ()  # the checks' warnings on an analyst's edit
    # The policy's say, when it was asked: {action, outcome, rule, reason}.
    policy: Json | None = None


def run_version() -> str:
    """The commit runs are recorded with: CHARGERESOLVE_VERSION when given (an image's build
    passes it), else `git describe --always --dirty` in the repository."""
    given = os.environ.get("CHARGERESOLVE_VERSION")
    if given:
        return given
    try:
        described = subprocess.run(
            ["git", "describe", "--always", "--dirty"], capture_output=True, text=True, timeout=5
        )
    except OSError:
        return "unknown"
    return described.stdout.strip() or "unknown"


def deadline(dispute: Json) -> datetime:
    return datetime.fromisoformat(dispute["evidence_due_by"])


class Rounds:
    def __init__(
        self,
        engine: AsyncEngine,
        systems: graph.Systems,
        checkpointer: BaseCheckpointSaver[Any] | None,
        tenant_id: str,
        version: str | None = None,
        policy: Policy | None = None,
        server: str = "processor",
    ):
        """`policy` is the merchant's (none: every decision is a person's); `server` names
        its processor, a fact the policy may use."""
        self._engine, self._processor, self._tenant_id = engine, systems.processor, tenant_id
        self._checkpointer = checkpointer
        self._policy, self._server = policy, server
        self._text_limit = systems.text_limit
        self._graph = graph.build(systems, checkpointer, self._before_submit)
        self._version = version or run_version()

    async def start_round(self, dispute_id: str) -> RunView:
        """Runs a new draft to approval. Settles the dispute's unfinished runs first, then
        refuses when the dispute isn't open or is past its deadline, already has a run going
        or awaiting approval, or has had this round submitted."""
        now = datetime.now(UTC)
        async with self._engine.begin() as conn:  # settled first, and kept if refused below
            await self._lock(conn, dispute_id)
            dispute = await self._dispute(dispute_id)
            await self._settle(conn, dispute)
        async with self._engine.begin() as conn:
            runs = await self._lock(conn, dispute_id)
            for run in runs:  # a call whose fate can't be known yet
                row = await self._latest_call(conn, run.thread_id)
                if run.status == "failed" and row is not None and row.answer is None:
                    after = (row.decided_at + STALE).astimezone().strftime("%H:%M")
                    raise RoundRefused(
                        "fate_unknown",
                        f"{dispute_id}: the last submission's fate is unknown; "
                        f"it can be settled after {after}",
                    )
            round_ = int(dispute.get("round", 1))  # 2 once the processor reopened it
            if dispute.get("closed_by") == "deadline":
                raise RoundRefused("deadline_passed", f"{dispute_id}: the deadline has passed")
            if dispute["status"] != "needs_response":
                raise RoundRefused("not_open", f"{dispute_id} is {dispute['status']}")
            if now > deadline(dispute):
                raise RoundRefused("deadline_passed", f"{dispute_id}: the deadline has passed")
            for run in runs:
                if run.status in ("running", "awaiting_approval"):
                    raise RoundRefused(run.status, f"{run.thread_id} is {run.status}")
                if run.round == round_ and run.status == "submitted":
                    raise RoundRefused("already_submitted", f"{run.thread_id} was submitted")
            number = max((run.run for run in runs), default=0) + 1
            thread_id = f"{self._tenant_id}:{dispute_id}:run-{number}"
            fight = self._ask("fight", dispute, now)
            if fight is not None and fight.outcome == "deny":
                await self._record_policy_accept(
                    conn, dispute_id, thread_id, round_, number, fight, now
                )
            else:
                await conn.execute(
                    insert(DisputeRun).values(
                        thread_id=thread_id,
                        tenant_id=self._tenant_id,
                        dispute_id=dispute_id,
                        round=round_,
                        run=number,
                        status="running",
                        status_changed_at=now,
                        version=self._version,
                    )
                )
        if fight is not None and fight.outcome == "deny":  # recorded: now the processor
            return await self._accept_by_policy(dispute, thread_id, round_, number, fight)
        config = _config(thread_id)
        attributes = {
            "langfuse.observation.type": "chain",
            "langfuse.session.id": self._session(dispute_id),
            "langfuse.trace.metadata.tenant": self._tenant_id,
            "dispute_id": dispute_id,
            "reason_code": dispute["reason_code"],
            "round": round_,
            "run": number,
        }
        with telemetry.TRACER.start_as_current_span("round", attributes=attributes):
            start = {"dispute_id": dispute_id, "round": round_, "trace": telemetry.carrier()}
            try:
                await self._drive(start, thread_id)
            except Exception:
                await self._set(thread_id, "failed")
                raise
        snapshot = await self._graph.aget_state(config)
        status = "awaiting_approval" if snapshot.interrupts else "failed"
        await self._set(thread_id, status)
        values = dict(snapshot.values)
        submit = self._ask("submit", dispute, datetime.now(UTC)) if _submittable(values) else None
        if status == "awaiting_approval" and submit is not None:
            if submit.outcome == "allow":
                view = await self.resume_round(thread_id, "approve", by=submit.rule)
                return dataclasses.replace(view, policy=_said("submit", submit))
            return RunView(
                dispute_id,
                thread_id,
                round_,
                number,
                status,
                values,
                policy=_said("submit", submit),
            )
        return RunView(dispute_id, thread_id, round_, number, status, values)

    async def awaiting(self, dispute_id: str) -> str | None:
        """The thread of the dispute's run awaiting approval, if there is one."""
        async with self._engine.connect() as conn:
            return await conn.scalar(
                select(DisputeRun.thread_id)
                .where(DisputeRun.tenant_id == self._tenant_id)
                .where(DisputeRun.dispute_id == dispute_id)
                .where(DisputeRun.status == "awaiting_approval")
            )

    async def latest(self, dispute_id: str) -> DisputeRun | None:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    select(DisputeRun)
                    .where(DisputeRun.tenant_id == self._tenant_id)
                    .where(DisputeRun.dispute_id == dispute_id)
                    .order_by(DisputeRun.run.desc())
                    .limit(1)
                )
            ).first()
        return DisputeRun(**row._mapping) if row else None

    async def decisions(self, thread_id: str) -> list[Decision]:
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(Decision)
                    .where(Decision.thread_id == thread_id)
                    .order_by(Decision.decided_at)
                )
            ).all()
        return [Decision(**row._mapping) for row in rows]

    async def view(self, thread_id: str) -> RunView:
        """The run as it stands, with its round's state from the checkpoint."""
        async with self._engine.connect() as conn:
            run = await self._run(conn, thread_id)
        values = dict((await self._graph.aget_state(_config(thread_id))).values)
        return RunView(
            run.dispute_id, thread_id, run.round, run.run, run.status, values, run.outcome
        )

    async def reviews(self, thread_id: str) -> list[Json]:
        """Each draft's review in the run, oldest first ({ok, fixes, by}), from the
        checkpoints: the state keeps only the last (for the evals)."""
        by_draft: dict[int, Json] = {}
        async for snapshot in self._graph.aget_state_history(_config(thread_id)):
            review, drafts = snapshot.values.get("review"), snapshot.values.get("drafts")
            if review and drafts and "reviewer" not in snapshot.next:  # after its review
                by_draft.setdefault(drafts, review)
        return [by_draft[n] for n in sorted(by_draft)]

    async def record_outcome(self, dispute: Json) -> str | None:
        """The issuer's decisions, once the processor shows them, recorded on the dispute's
        submitted runs that have none yet: an earlier round's was lost (the processor
        reopened the dispute for another), the current round's is the dispute's status.
        Returns the current round's, or none while the issuer decides."""
        round_ = int(dispute.get("round", 1))
        outcome = _outcome(dispute)
        submitted = (
            update(DisputeRun)
            .where(DisputeRun.tenant_id == self._tenant_id)
            .where(DisputeRun.dispute_id == dispute["dispute_id"])
            .where(DisputeRun.status == "submitted")
            .where(DisputeRun.outcome.is_(None))
        )
        async with self._engine.begin() as conn:
            await conn.execute(submitted.where(DisputeRun.round < round_).values(outcome="lost"))
            if outcome is not None:
                await conn.execute(
                    submitted.where(DisputeRun.round == round_).values(outcome=outcome)
                )
        return outcome

    async def forget(self, dispute_id: str) -> int:
        """Deletes the checkpoints of the dispute's runs, once it has closed (DESIGN.md
        section 10.4); the runs and their decisions stay. Returns how many runs had them."""
        async with self._engine.connect() as conn:
            threads = (
                await conn.scalars(
                    select(DisputeRun.thread_id)
                    .where(DisputeRun.tenant_id == self._tenant_id)
                    .where(DisputeRun.dispute_id == dispute_id)
                )
            ).all()
        if self._checkpointer is not None:
            for thread_id in threads:
                await self._checkpointer.adelete_thread(thread_id)
        return len(threads)

    async def resume_round(
        self,
        thread_id: str,
        action: Action,
        fields: dict[str, Json] | None = None,
        *,
        by: str,
        reason: str | None = None,
    ) -> RunView:
        """Carries out the decision on a run awaiting approval: approve or edit submits the
        draft; accept accepts the dispute at the processor; fight (when there is no draft yet)
        writes one and returns to approval; drop ends the run without calling the processor.
        The decision is recorded first, with the recommendation it followed or overrode.
        After the deadline, only drop is accepted."""
        now = datetime.now(UTC)
        config = _config(thread_id)
        warnings: list[str] = []
        async with self._engine.begin() as conn:
            run = (
                await conn.execute(
                    select(DisputeRun)
                    .where(DisputeRun.tenant_id == self._tenant_id)
                    .where(DisputeRun.thread_id == thread_id)
                    .with_for_update()
                )
            ).first()
            if run is None:
                raise RoundRefused("not_found", f"No run {thread_id}")
            if run.status != "awaiting_approval":
                raise RoundRefused(run.status, f"{thread_id} is {run.status}")
            state = (await self._graph.aget_state(config)).values
            if action != "drop" and now > deadline(state["dispute"]):
                raise RoundRefused(
                    "deadline_passed", f"{run.dispute_id}: the deadline has passed; only drop"
                )
            draft: dict[str, Json] = state.get("draft") or {}
            if action in ("approve", "edit") and not draft:
                raise RoundRefused(
                    "no_draft", f"{run.dispute_id}: there is no draft; accept, fight, or drop"
                )
            if action == "fight" and draft:
                raise RoundRefused(
                    "already_drafted",
                    f"{run.dispute_id}: the draft is written; approve, edit, accept, or drop",
                )
            assessment: Json = state.get("assessment") or {}
            known = _known(state)
            final: dict[str, Json] | None = None
            if action == "approve":
                final = draft
            elif action == "edit":
                fields = fields or {}
                warnings = graph.edit_warnings(fields, state.get("evidence", []))
                merged = {**draft, **fields}
                final = {k: f for k, f in merged.items() if str(f.get("text", "")).strip()}
            limit = self._text_limit
            if final is not None and limit is not None and graph.text_length(final) > limit:
                raise RoundRefused(
                    "too_long",
                    f"{run.dispute_id}: the fields' text is {graph.text_length(final):,} "
                    f"characters; the processor takes at most {limit:,}: edit to shorten it",
                )
            calls = action in CALLS_PROCESSOR
            await conn.execute(
                insert(Decision).values(
                    id=uuid.uuid4(),
                    thread_id=thread_id,
                    decision=action,
                    decided_by=by,
                    decided_at=now,
                    waited_s=int((now - run.status_changed_at).total_seconds()),
                    reason=mask(reason, known) if reason else None,
                    fields=final,
                    draft_fields=_masked(draft, known) if draft else None,
                    review=_masked(state.get("review"), known) if draft else None,
                    edited_fields=sorted(fields) if action == "edit" and fields else None,
                    warnings=_masked(warnings, known) if action == "edit" else None,
                    idempotency_key=graph.idempotency_key(run.dispute_id, run.round)
                    if calls
                    else None,
                    answer=None if calls else "none_needed",
                    recommendation=assessment.get("recommendation"),
                    assessment=_assessed(assessment, known),
                )
            )
            await conn.execute(
                update(DisputeRun)
                .where(DisputeRun.thread_id == thread_id)
                .values(status="running", status_changed_at=now)
            )
        decision: Json = {"action": action}
        if action == "edit":
            decision["fields"] = fields or {}
        attributes = {
            "langfuse.observation.type": "chain",
            "dispute_id": run.dispute_id,
            "action": action,
        }
        parent = telemetry.continued(state.get("trace"))
        with telemetry.TRACER.start_as_current_span("decision", parent, attributes=attributes):
            try:
                await self._drive(Command(resume=decision), thread_id)
            except Exception:
                await self._set(thread_id, "failed")  # the answer stays empty: settled later
                raise
        snapshot = await self._graph.aget_state(config)
        values = dict(snapshot.values)
        submission: Json = values.get("submission") or {}
        outcome = _outcome(submission)
        answered = "refused" not in submission and submission.get("status") is not None
        if action == "drop":
            status = "dropped"
        elif action == "fight":
            status = "awaiting_approval" if snapshot.interrupts else "failed"
            await self._set(thread_id, status)
            return RunView(run.dispute_id, thread_id, run.round, run.run, status, values)
        elif action == "accept":
            status = (
                "accepted" if answered and submission.get("closed_by") == "merchant" else "failed"
            )
        else:
            status = "submitted" if answered else "failed"
        async with self._engine.begin() as conn:
            if calls:
                await self._answer(conn, thread_id, "answered", submission)
            await self._set(thread_id, status, outcome=outcome, decided=True, conn=conn)
        return RunView(
            run.dispute_id, thread_id, run.round, run.run, status, values, outcome, tuple(warnings)
        )

    async def settle(self, dispute: Json) -> list[str]:
        """Settles the dispute's unfinished runs, given the dispute as the processor shows it
        now; returns what changed, one line per run."""
        async with self._engine.begin() as conn:
            await self._lock(conn, dispute["dispute_id"])
            return await self._settle(conn, dispute)

    # The policy.

    def _ask(self, action: str, dispute: Json, now: datetime) -> PolicyDecision | None:
        if self._policy is None:
            return None
        amount = Decimal(re.sub(r"[^\d.]", "", str(dispute["amount"]).split()[0]))  # 84.00 USD
        facts = policy_facts(
            PolicyDispute(amount, dispute["reason_code"], self._server, deadline(dispute)), now
        )
        return evaluate(self._policy, action, facts)

    async def _record_policy_accept(
        self,
        conn: AsyncConnection,
        dispute_id: str,
        thread_id: str,
        round_: int,
        number: int,
        decided: PolicyDecision,
        now: datetime,
    ) -> None:
        """A run with no graph and no checkpoints, holding the policy's accept, recorded
        before the processor is called, so a run that stops part way is settled like any
        other."""
        await conn.execute(
            insert(DisputeRun).values(
                thread_id=thread_id,
                tenant_id=self._tenant_id,
                dispute_id=dispute_id,
                round=round_,
                run=number,
                status="running",
                status_changed_at=now,
                version=self._version,
            )
        )
        await conn.execute(
            insert(Decision).values(
                id=uuid.uuid4(),
                thread_id=thread_id,
                decision="accept",
                decided_by=decided.rule,
                decided_at=now,
                waited_s=0,
                reason=decided.reason,
                idempotency_key=graph.idempotency_key(dispute_id, round_),
                answer=None,
            )
        )

    async def _accept_by_policy(
        self, dispute: Json, thread_id: str, round_: int, number: int, decided: PolicyDecision
    ) -> RunView:
        """Accepts the dispute at the processor, once, before any agent runs."""
        dispute_id = dispute["dispute_id"]
        said = _said("fight", decided)
        attributes = {
            "langfuse.observation.type": "chain",
            "langfuse.session.id": self._session(dispute_id),
            "langfuse.trace.metadata.tenant": self._tenant_id,
            "dispute_id": dispute_id,
            "decided_by": decided.rule,
        }
        with telemetry.TRACER.start_as_current_span("accept_by_policy", attributes=attributes):
            try:
                answer = await self._processor.call("accept_dispute", {"dispute_id": dispute_id})
            except ToolRefused as exc:  # nothing was accepted: the run failed, answered
                refused = {"refused": exc.code, "message": exc.message}
                async with self._engine.begin() as conn:
                    await self._answer(conn, thread_id, "answered", refused)
                    await self._set(thread_id, "failed", decided=True, conn=conn)
                state = {"dispute": dispute, "submission": refused}
                return RunView(dispute_id, thread_id, round_, number, "failed", state, policy=said)
        async with self._engine.begin() as conn:
            await self._answer(conn, thread_id, "answered", answer)
            await self._set(thread_id, "accepted", outcome="lost", decided=True, conn=conn)
        state = {"dispute": dispute, "submission": answer}
        return RunView(
            dispute_id, thread_id, round_, number, "accepted", state, "lost", policy=said
        )

    # Settling.

    async def _settle(self, conn: AsyncConnection, dispute: Json) -> list[str]:
        now = datetime.now(UTC)
        changes = []
        for run in await self._lock(conn, dispute["dispute_id"]):
            row = await self._latest_call(conn, run.thread_id)
            if run.status == "awaiting_approval" and now > deadline(dispute):
                change = await self._expire(conn, run, now)
            elif (run.status == "running" and now - run.status_changed_at > STALE) or (
                run.status == "failed"
                and row is not None
                and row.answer is None
                and now - row.decided_at > STALE
            ):
                change = await self._resolve(conn, run, row, dispute)
            else:
                continue
            changes.append(f"{run.thread_id}: {change}")
            attributes = {
                "langfuse.observation.type": "chain",
                "langfuse.session.id": self._session(run.dispute_id),
                "langfuse.trace.metadata.tenant": self._tenant_id,
                "dispute_id": run.dispute_id,
                "thread_id": run.thread_id,
                "found": run.status,
                "change": change,
            }
            with telemetry.TRACER.start_as_current_span("settle", attributes=attributes):
                pass
        return changes

    async def _expire(self, conn: AsyncConnection, run: Any, now: datetime) -> str:
        state = (await self._graph.aget_state(_config(run.thread_id))).values
        draft = state.get("draft")
        known = _known(state)
        await conn.execute(
            insert(Decision).values(
                id=uuid.uuid4(),
                thread_id=run.thread_id,
                decision="drop",
                decided_by="deadline",
                decided_at=now,
                waited_s=int((now - run.status_changed_at).total_seconds()),
                draft_fields=_masked(draft, known) if draft else None,
                review=_masked(state.get("review"), known) if draft else None,
                answer="none_needed",
                recommendation=(state.get("assessment") or {}).get("recommendation"),
                assessment=_assessed(state.get("assessment") or {}, known),
            )
        )
        await self._set(run.thread_id, "expired", decided=True, conn=conn)
        return "expired: the deadline passed while it awaited approval"

    async def _resolve(self, conn: AsyncConnection, run: Any, row: Any, dispute: Json) -> str:
        """A run that stopped part way: what reached the processor decides its status."""
        if row is None:
            await self._set(run.thread_id, "failed", conn=conn)
            return "failed: it stopped before any decision, so nothing was sent"
        if row.answer is not None:
            await self._set(run.thread_id, "failed", conn=conn)
            return f"failed: it stopped after the processor answered ({row.answer})"
        if row.decision == "accept" and dispute.get("closed_by") == "merchant":
            await self._answer(conn, run.thread_id, "answered", dispute)
            await self._set(run.thread_id, "accepted", outcome="lost", decided=True, conn=conn)
            return "accepted: the processor has it accepted"
        submitted = dispute.get("submission") or {}
        if row.decision != "accept" and submitted.get("idempotency_key") == row.idempotency_key:
            await self._answer(conn, run.thread_id, "answered", dispute)
            outcome = _outcome(dispute)
            await self._set(run.thread_id, "submitted", outcome=outcome, decided=True, conn=conn)
            return f"submitted: the processor has its submission ({dispute['status']})"
        if dispute["status"] == "needs_response":
            await self._answer(conn, run.thread_id, "not_sent", None)
            await self._set(run.thread_id, "failed", conn=conn)
            return "failed: the submission never reached the processor"
        await self._answer(conn, run.thread_id, "closed_elsewhere", dispute)
        await self._set(run.thread_id, "failed", conn=conn)
        return f"failed: the dispute was closed some other way ({dispute.get('closed_by')})"

    async def _before_submit(self, thread_id: str, dispute_id: str, key: str) -> Json | None:
        """Refuses when another run of this round submitted or accepted, or may have: its
        decision has this key and an answer that is a submission or an acceptance, or still
        empty. That run is settled."""
        async with self._engine.begin() as conn:
            await self._lock(conn, dispute_id)
            rows = (
                await conn.execute(
                    select(Decision)
                    .join(DisputeRun, DisputeRun.thread_id == Decision.thread_id)
                    .where(DisputeRun.tenant_id == self._tenant_id)
                    .where(DisputeRun.dispute_id == dispute_id)
                    .where(Decision.idempotency_key == key)
                    .where(Decision.thread_id != thread_id)
                    .where(Decision.decision.in_(CALLS_PROCESSOR))
                )
            ).all()
            others = [
                r
                for r in rows
                if r.answer is None
                or (r.answer == "answered" and _answered_round(r.processor_answer or {}))
            ]
            if not others:
                return None
            dispute = await self._dispute(dispute_id)
            for other in others:
                if other.answer is None:
                    run = await self._run(conn, other.thread_id)
                    await self._resolve(conn, run, other, dispute)
            names = ", ".join(sorted({o.thread_id for o in others}))
            return {
                "refused": "round_already_answered",
                "message": f"{names} answered this round, or may have; it has been settled",
            }

    # Records.

    async def _lock(self, conn: AsyncConnection, dispute_id: str) -> Sequence[Any]:
        """The dispute's runs, locked until the transaction ends."""
        return (
            await conn.execute(
                select(DisputeRun)
                .where(DisputeRun.tenant_id == self._tenant_id)
                .where(DisputeRun.dispute_id == dispute_id)
                .order_by(DisputeRun.run)
                .with_for_update()
            )
        ).all()

    async def _run(self, conn: AsyncConnection, thread_id: str) -> Any:
        return (
            await conn.execute(select(DisputeRun).where(DisputeRun.thread_id == thread_id))
        ).one()

    async def _latest_call(self, conn: AsyncConnection, thread_id: str) -> Any:
        """The run's latest decision that calls the processor: approve, edit, or accept."""
        return (
            await conn.execute(
                select(Decision)
                .where(Decision.thread_id == thread_id)
                .where(Decision.decision.in_(CALLS_PROCESSOR))
                .order_by(Decision.decided_at.desc())
                .limit(1)
            )
        ).first()

    async def _answer(
        self, conn: AsyncConnection, thread_id: str, answer: str, processor: Json | None
    ) -> None:
        """Fills in the empty answer of the run's latest call, once."""
        row = await self._latest_call(conn, thread_id)
        if row is None or row.answer is not None:
            return
        await conn.execute(
            update(Decision)
            .where(Decision.id == row.id)
            .values(answer=answer, processor_answer=processor, answered_at=datetime.now(UTC))
        )

    async def _dispute(self, dispute_id: str) -> Json:
        try:
            return await self._processor.call("get_dispute", {"dispute_id": dispute_id})
        except ToolRefused as exc:
            raise RoundRefused(exc.code, exc.message) from exc

    async def _drive(self, start: Any, thread_id: str) -> None:
        """Runs the graph, touching the run after each step so a live run isn't taken for
        a crashed one. Its model calls name the dispute, for the budget per dispute, and the
        names the round knows, for Langfuse."""
        dispute_id = thread_id.split(":")[1]  # <merchant>:<dispute_id>:run-<n>
        token = DISPUTE.set(dispute_id)
        # The names the round's records hold, for Langfuse; its tool calls add to them.
        known = _known((await self._graph.aget_state(_config(thread_id))).values)
        names_token = NAMES.set(known)
        try:
            async for _ in self._graph.astream(start, _config(thread_id), stream_mode="updates"):
                async with self._engine.begin() as conn:
                    await conn.execute(
                        update(DisputeRun)
                        .where(DisputeRun.thread_id == thread_id)
                        .values(status_changed_at=datetime.now(UTC))
                    )
        finally:
            NAMES.reset(names_token)
            DISPUTE.reset(token)

    async def _set(
        self,
        thread_id: str,
        status: str,
        *,
        outcome: str | None = None,
        decided: bool = False,
        conn: AsyncConnection | None = None,
    ) -> None:
        now = datetime.now(UTC)
        values: Json = {"status": status, "outcome": outcome, "status_changed_at": now}
        if decided:
            values["decided_at"] = now
        statement = update(DisputeRun).where(DisputeRun.thread_id == thread_id).values(**values)
        if conn is not None:
            await conn.execute(statement)
            return
        async with self._engine.begin() as own:
            await own.execute(statement)

    def _session(self, dispute_id: str) -> str:
        return f"{self._tenant_id}:{dispute_id}"


def _answered_round(dispute: Json) -> bool:
    """The processor's answer shows the round answered: evidence submitted, or accepted."""
    return bool(dispute.get("submission")) or dispute.get("closed_by") == "merchant"


def _assessed(assessment: Json, known: set[str]) -> Json | None:
    """What a decision records of the recommendation: its reason (masked), sources, and
    whether the rules alone decided."""
    if not assessment:
        return None
    keep = ("reason", "sources", "by", "flagged")
    masked: Json = _masked({k: assessment[k] for k in keep if k in assessment}, known)
    return masked


def _submittable(state: Json) -> bool:
    """A round the policy may submit without a person: a recommendation to fight, and a draft
    the reviewer passed with no fixes left (the deadline is checked on approval)."""
    review: Json = state.get("review") or {}
    return (
        (state.get("assessment") or {}).get("recommendation") == "fight"
        and bool(state.get("draft"))
        and bool(review.get("ok"))
        and not review.get("fixes")
    )


def _said(action: str, decided: PolicyDecision) -> Json:
    return {
        "action": action,
        "outcome": decided.outcome,
        "rule": decided.rule,
        "reason": decided.reason,
    }


def _outcome(dispute: Json) -> str | None:
    status = dispute.get("status")
    return status if status in ("won", "lost") else None


def _masked(value: Any, known: set[str]) -> Any:
    """Emails, phone numbers, and the round's known names masked in every string."""
    if isinstance(value, str):
        return mask(value, known)
    if isinstance(value, dict):
        return {k: _masked(v, known) for k, v in value.items()}
    if isinstance(value, list):
        return [_masked(v, known) for v in value]
    return value


def _known(state: Json) -> set[str]:
    """The names in the round's records: the people a masked column must not name."""
    return record_names(state.get("records") or {})


def _config(thread_id: str) -> Any:
    return {"configurable": {"thread_id": thread_id}}
