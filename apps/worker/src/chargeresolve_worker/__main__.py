"""Runs the worker (DESIGN.md section 2.4): wires each merchant's systems and round graph
once, creates or updates each merchant's intake schedule, and runs the workflows and their
activities on the task queue until stopped. A merchant whose systems can't be wired (a
missing token, such as the Stripe merchant's without its keys) is skipped, with a line
saying why. Needs Temporal (`make up`), the database, the gateway, and the MCP servers.

uv run python -m chargeresolve_worker      (make run-worker)
"""

import asyncio
import logging
import signal
from contextlib import AsyncExitStack
from datetime import timedelta
from pathlib import Path

from temporalio.client import (
    Client,
    Schedule,
    ScheduleActionStartWorkflow,
    ScheduleAlreadyRunningError,
    ScheduleIntervalSpec,
    ScheduleOverlapPolicy,
    SchedulePolicy,
    ScheduleSpec,
    ScheduleUpdate,
    ScheduleUpdateInput,
)
from temporalio.worker import Worker

import chargeresolve_telemetry as telemetry
from chargeresolve_agents.settings import Settings
from chargeresolve_agents.wiring import MERCHANTS_DIR, Wired, wired
from chargeresolve_agents.workflow import TASK_QUEUE, intake_id
from chargeresolve_worker.activities import DisputeActivities
from chargeresolve_worker.metrics import CountFailures, Gauges
from chargeresolve_worker.workflows import DisputeWorkflow, IntakeWorkflow

INTAKE_EVERY = timedelta(minutes=2)
log = logging.getLogger("chargeresolve_worker")


def merchants(merchants_dir: Path = MERCHANTS_DIR) -> list[str]:
    """The merchants in config/merchants: each directory with a merchant.yaml."""
    return sorted(p.parent.name for p in merchants_dir.glob("*/merchant.yaml"))


def intake_schedule(merchant: str) -> Schedule:
    """Intake for the merchant every 2 minutes; a run still going when the next is due is
    left to finish, and the next skipped."""
    return Schedule(
        action=ScheduleActionStartWorkflow(
            IntakeWorkflow.run, merchant, id=intake_id(merchant), task_queue=TASK_QUEUE
        ),
        spec=ScheduleSpec(intervals=[ScheduleIntervalSpec(every=INTAKE_EVERY)]),
        policy=SchedulePolicy(overlap=ScheduleOverlapPolicy.SKIP),
    )


async def schedule_intake(client: Client, merchant: str) -> None:
    """Creates the merchant's intake schedule, or updates it to the current one."""
    schedule = intake_schedule(merchant)
    try:
        await client.create_schedule(intake_id(merchant), schedule)
    except ScheduleAlreadyRunningError:

        def replace(_: ScheduleUpdateInput) -> ScheduleUpdate:
            return ScheduleUpdate(schedule=schedule)

        await client.get_schedule_handle(intake_id(merchant)).update(replace)


def stop_on_signals() -> asyncio.Event:
    """Set on SIGTERM (a container being stopped) or SIGINT (Ctrl-C)."""
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)
    return stop


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    telemetry.setup("chargeresolve-worker")
    settings = Settings()
    async with AsyncExitStack() as stack:
        served: dict[str, Wired] = {}
        for merchant in merchants():
            try:
                served[merchant] = await stack.enter_async_context(
                    wired(Settings(merchant=merchant))
                )
            except RuntimeError as exc:
                log.warning("Skipping %s: %s", merchant, exc)
        client = await Client.connect(settings.temporal_address)
        for merchant in served:
            await schedule_intake(client, merchant)
            log.info(
                "Intake for %s every %d minutes", merchant, INTAKE_EVERY // timedelta(minutes=1)
            )
        worker = Worker(
            client,
            task_queue=TASK_QUEUE,
            workflows=[IntakeWorkflow, DisputeWorkflow],
            activities=DisputeActivities(served).all(),
            interceptors=[CountFailures()],
            # Stopped: running activities get this long to finish before they're cancelled;
            # an interrupted round is settled and tried again (DESIGN.md section 2.4).
            graceful_shutdown_timeout=timedelta(seconds=20),
        )
        stop = stop_on_signals()
        log.info("Worker running on task queue %s", TASK_QUEUE)
        gauges = asyncio.create_task(Gauges({m: w.engine for m, w in served.items()}).run())
        async with worker:
            await stop.wait()
        gauges.cancel()
        log.info("Worker stopped")


if __name__ == "__main__":
    asyncio.run(main())
