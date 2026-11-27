"""Forgets the merchant's runs, their decisions, their checkpoints, and the disputes polling
recorded (with its cursor), for a fresh seed: the seed replaces the processor's disputes, so
what was recorded against the old ones no longer applies (`make seed` runs this after
seeding). The seed reuses dispute ids, so the merchant's model calls are also unlinked from
their disputes (metering keeps the calls and their cost), starting each dispute's budget
afresh. Kept for a merchant whose systems aren't simulated.

python -m chargeresolve_agents.reset
"""

import asyncio
from pathlib import Path

import yaml
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import delete, make_url, select, update
from sqlalchemy.ext.asyncio import create_async_engine

from chargeresolve_agents.settings import Settings
from chargeresolve_db.models import Decision, Dispute, DisputeRun, Metering, PollCursor


async def reset(settings: Settings) -> int:
    """Deletes the merchant's runs, their decisions, their checkpoint threads, its recorded
    disputes, and its poll cursor; returns how many runs."""
    engine = create_async_engine(settings.database_url)
    url = make_url(settings.database_url).set(drivername="postgresql")
    try:
        async with AsyncPostgresSaver.from_conn_string(
            url.render_as_string(hide_password=False)
        ) as checkpointer:
            await checkpointer.setup()
            async with engine.begin() as conn:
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
    return len(threads)


def main() -> None:
    settings = Settings()
    path = Path("config/merchants") / settings.merchant / "merchant.yaml"
    simulated = (yaml.safe_load(path.read_text()) or {}).get("simulated", {})
    if not (simulated.get("store") and simulated.get("processor")):
        print(f"Runs: kept for {settings.merchant}, whose systems aren't simulated")
        return
    count = asyncio.run(reset(settings))
    print(f"Runs: {count} forgotten for {settings.merchant}")


if __name__ == "__main__":
    main()
