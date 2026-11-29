"""Forgets the merchant's runs, their decisions, their checkpoints, and the disputes polling
recorded (with its cursor), for a fresh seed: the seed replaces the processor's disputes, so
what was recorded against the old ones no longer applies (`make seed` runs this after
seeding). The seed reuses dispute ids, so the merchant's model calls are also unlinked from
their disputes (metering keeps the calls and their cost), starting each dispute's budget
afresh. The workflows of the disputes it forgets are ended too, when Temporal is running: the
seed reuses dispute ids, and a workflow still running under one would keep the new dispute
with that id from getting its own. Kept for a merchant whose systems aren't simulated.

python -m chargeresolve_agents.reset
"""

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import yaml
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import delete, make_url, select, update
from sqlalchemy.ext.asyncio import create_async_engine
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.service import RPCError, RPCStatusCode

from chargeresolve_agents import deciding
from chargeresolve_agents.settings import Settings
from chargeresolve_agents.workflow import dispute_id
from chargeresolve_db.models import Decision, Dispute, DisputeRun, Metering, PollCursor

ENDED = "make seed replaced the merchant's disputes"


@dataclass(frozen=True)
class Reset:
    runs: int  # forgotten
    workflows: int | None  # ended; none without Temporal


async def end_workflows(client: Client, merchant: str, disputes: Iterable[str]) -> int:
    """Ends (terminates) the running workflow of each of the merchant's disputes; those
    closed, and disputes without one, are passed over. Returns how many were ended."""
    ended = 0
    for dispute in disputes:
        handle = client.get_workflow_handle(dispute_id(merchant, dispute))
        try:
            described = await handle.describe()
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                continue
            raise
        if described.status == WorkflowExecutionStatus.RUNNING:
            await handle.terminate(reason=ENDED)
            ended += 1
    return ended


async def reset(settings: Settings, temporal: Client | None) -> Reset:
    """Ends the running workflows of the merchant's recorded disputes (with `temporal`), then
    deletes its runs, their decisions, their checkpoint threads, its recorded disputes, and
    its poll cursor."""
    engine = create_async_engine(settings.database_url)
    url = make_url(settings.database_url).set(drivername="postgresql")
    try:
        async with AsyncPostgresSaver.from_conn_string(
            url.render_as_string(hide_password=False)
        ) as checkpointer:
            await checkpointer.setup()
            async with engine.begin() as conn:
                recorded = (
                    await conn.scalars(
                        select(Dispute.dispute_id).where(Dispute.tenant_id == settings.merchant)
                    )
                ).all()
                ended = (
                    await end_workflows(temporal, settings.merchant, recorded)
                    if temporal is not None
                    else None
                )
                threads = (
                    await conn.scalars(
                        select(DisputeRun.thread_id).where(
                            DisputeRun.tenant_id == settings.merchant
                        )
                    )
                ).all()
                for thread_id in threads:
                    await checkpointer.adelete_thread(thread_id)
                await conn.execute(delete(Decision).where(Decision.thread_id.in_(threads)))
                await conn.execute(
                    delete(DisputeRun).where(DisputeRun.tenant_id == settings.merchant)
                )
                await conn.execute(delete(Dispute).where(Dispute.tenant_id == settings.merchant))
                await conn.execute(
                    delete(PollCursor).where(PollCursor.tenant_id == settings.merchant)
                )
                await conn.execute(
                    update(Metering)
                    .where(Metering.tenant_id == settings.merchant)
                    .where(Metering.dispute_id.is_not(None))
                    .values(dispute_id=None)
                )
    finally:
        await engine.dispose()
    return Reset(len(threads), ended)


async def _main(settings: Settings) -> Reset:
    return await reset(settings, await deciding.temporal(settings.temporal_address))


def main() -> None:
    settings = Settings()
    path = Path("config/merchants") / settings.merchant / "merchant.yaml"
    simulated = (yaml.safe_load(path.read_text()) or {}).get("simulated", {})
    if not (simulated.get("store") and simulated.get("processor")):
        print(f"Runs: kept for {settings.merchant}, whose systems aren't simulated")
        return
    done = asyncio.run(_main(settings))
    print(f"Runs: {done.runs} forgotten for {settings.merchant}")
    if done.workflows is None:
        print(f"Workflows: Temporal isn't running at {settings.temporal_address}; none ended")
    else:
        print(f"Workflows: {done.workflows} ended for {settings.merchant}")


if __name__ == "__main__":
    main()
