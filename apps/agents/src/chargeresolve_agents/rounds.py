"""Running a dispute's round: start_round runs the graph to approval, resume_round carries
out the person's decision. The CLI calls only these two; in step 4 they become Temporal
activities.

Each start is a new run on its own checkpoint thread, `<dispute_id>:<run>`, recorded in
dispute_runs. The submission's idempotency key is `<dispute_id>:<round>`, so a round is
submitted once however many runs it takes; a dropped run never used its key.

One trace per round: start_round opens the round's span, and the graph state keeps its
trace context, so resume_round's span continues the same trace in another process.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

import chargeresolve_telemetry as telemetry
from chargeresolve_adapters.mcp import ToolRefused
from chargeresolve_agents.tools import ToolCaller
from chargeresolve_db.models import DisputeRun

Json = dict[str, Any]
ROUND = 1  # second rounds arrive with step 4
Action = Literal["approve", "edit", "drop"]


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
    status: str  # running, awaiting_approval, submitted, dropped, failed
    state: Json  # the graph's state: evidence, draft, review, submission
    outcome: str | None = None


class Rounds:
    def __init__(
        self,
        engine: AsyncEngine,
        graph: CompiledStateGraph,  # type: ignore[type-arg]
        processor: ToolCaller,
        tenant_id: str,
    ):
        self._engine, self._graph, self._processor = engine, graph, processor
        self._tenant_id = tenant_id

    async def start_round(self, dispute_id: str) -> RunView:
        """Runs a new draft to approval. Refuses when the dispute isn't open, already has a
        run awaiting approval, or has had this round submitted."""
        try:
            dispute = await self._processor.call("get_dispute", {"dispute_id": dispute_id})
        except ToolRefused as exc:
            raise RoundRefused(exc.code, exc.message) from exc
        if dispute["status"] != "needs_response":
            raise RoundRefused("not_open", f"{dispute_id} is {dispute['status']}")
        async with self._engine.begin() as conn:
            runs = (
                await conn.execute(
                    select(
                        DisputeRun.run, DisputeRun.round, DisputeRun.status, DisputeRun.thread_id
                    )
                    .where(DisputeRun.tenant_id == self._tenant_id)
                    .where(DisputeRun.dispute_id == dispute_id)
                    .with_for_update()
                )
            ).all()
            for run in runs:
                if run.status in ("running", "awaiting_approval"):
                    raise RoundRefused(run.status, f"{run.thread_id} is {run.status}")
                if run.round == ROUND and run.status == "submitted":
                    raise RoundRefused("already_submitted", f"{run.thread_id} was submitted")
            number = max((run.run for run in runs), default=0) + 1
            thread_id = f"{dispute_id}:{number}"
            await conn.execute(
                insert(DisputeRun).values(
                    thread_id=thread_id,
                    tenant_id=self._tenant_id,
                    dispute_id=dispute_id,
                    round=ROUND,
                    run=number,
                    status="running",
                )
            )
        config = _config(thread_id)
        attributes = {
            "langfuse.observation.type": "chain",
            "langfuse.session.id": dispute_id,
            "langfuse.trace.metadata.tenant": self._tenant_id,
            "dispute_id": dispute_id,
            "reason_code": dispute["reason_code"],
            "round": ROUND,
            "run": number,
        }
        with telemetry.TRACER.start_as_current_span("round", attributes=attributes):
            start = {"dispute_id": dispute_id, "round": ROUND, "trace": telemetry.carrier()}
            try:
                await self._graph.ainvoke(start, config)
            except Exception:
                await self._set(thread_id, "failed")
                raise
        snapshot = await self._graph.aget_state(config)
        status = "awaiting_approval" if snapshot.interrupts else "failed"
        await self._set(thread_id, status)
        return RunView(dispute_id, thread_id, ROUND, number, status, dict(snapshot.values))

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

    async def resume_round(
        self, thread_id: str, action: Action, fields: dict[str, Json] | None = None
    ) -> RunView:
        """Carries out the decision on a run awaiting approval: approve or edit submits,
        drop ends the run without submitting."""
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
            await conn.execute(
                update(DisputeRun).where(DisputeRun.thread_id == thread_id).values(status="running")
            )
        config = _config(thread_id)
        state = (await self._graph.aget_state(config)).values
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
                await self._graph.ainvoke(Command(resume=decision), config)
            except Exception:
                await self._set(thread_id, "failed")
                raise
        values = dict((await self._graph.aget_state(config)).values)
        submission = values.get("submission") or {}
        outcome = submission.get("status")
        if action == "drop":
            status = "dropped"
        elif outcome is not None:
            status = "submitted"
        else:
            status = "failed"
        await self._set(thread_id, status, outcome=outcome, decided=True)
        return RunView(run.dispute_id, thread_id, run.round, run.run, status, values, outcome)

    async def _set(
        self, thread_id: str, status: str, *, outcome: str | None = None, decided: bool = False
    ) -> None:
        values: Json = {"status": status, "outcome": outcome}
        if decided:
            values["decided_at"] = datetime.now(UTC)
        async with self._engine.begin() as conn:
            await conn.execute(
                update(DisputeRun).where(DisputeRun.thread_id == thread_id).values(**values)
            )


def _config(thread_id: str) -> Any:
    return {"configurable": {"thread_id": thread_id}}
