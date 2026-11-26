"""Forgets the merchant's runs, their decisions, and their checkpoints, for a fresh seed:
the seed replaces the processor's disputes, so runs recorded against the old ones no longer
apply (`make seed` runs this after seeding). Kept for a merchant whose systems aren't
simulated.

python -m chargeresolve_agents.reset
"""

import asyncio
from pathlib import Path

import yaml
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from sqlalchemy import delete, make_url, select
from sqlalchemy.ext.asyncio import create_async_engine

from chargeresolve_agents.settings import Settings
from chargeresolve_db.models import Decision, DisputeRun


async def reset(settings: Settings) -> int:
    """Deletes the merchant's runs, their decisions, and their checkpoint threads; returns
    how many runs."""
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
