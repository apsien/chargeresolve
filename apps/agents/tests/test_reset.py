"""The reset `make seed` runs: the workflows of the merchant's recorded disputes are ended
(only those still running, only the merchant's), and without Temporal the runs are still
forgotten."""

import asyncio
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from temporalio import workflow
from temporalio.client import Client, WorkflowExecutionStatus
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from chargeresolve_agents.reset import ENDED, reset
from chargeresolve_agents.settings import Settings
from chargeresolve_agents.workflow import dispute_id

pytestmark = [pytest.mark.anyio, pytest.mark.timeout(60, method="thread")]

ALEMBIC_INI = Path(__file__).parents[3] / "libs" / "db" / "alembic.ini"
MERCHANT = "larkfield-outdoor"
OTHER = "larkfield-outdoor-stripe"
QUEUE = "reset-test"


@workflow.defn(name="waits")
class Waits:
    """Stands in for a dispute's workflow: runs until it's ended."""

    @workflow.run
    async def run(self) -> None:
        await workflow.wait_condition(lambda: False)


@workflow.defn(name="done")
class Done:
    @workflow.run
    async def run(self) -> None:
        return None


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("chargeresolve_reset_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    return url


@pytest.fixture
def recorded(database_url: str) -> Callable[[str, list[str]], None]:
    """Records disputes for a merchant, as polling would."""

    def record(merchant: str, disputes: list[str]) -> None:
        engine = create_engine(database_url)
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO merchants (id, name) VALUES (:m, :m) ON CONFLICT DO NOTHING"),
                {"m": merchant},
            )
            for dispute in disputes:
                conn.execute(
                    text(
                        "INSERT INTO disputes (tenant_id, dispute_id, processor, reason_code,"
                        " amount, opened_at, evidence_due_by) VALUES (:m, :d, 'processor',"
                        " 'fraudulent', '78.10 USD', :t, :t)"
                    ),
                    {"m": merchant, "d": dispute, "t": datetime.now(UTC)},
                )
        engine.dispose()

    return record


@pytest.fixture(scope="module")
async def env() -> AsyncIterator[WorkflowEnvironment]:
    async with await WorkflowEnvironment.start_time_skipping() as env:
        yield env


@pytest.fixture
async def client(env: WorkflowEnvironment) -> AsyncIterator[Client]:
    # Unsandboxed: the sandbox re-imports a workflow's module, which a test module can't be.
    async with Worker(
        env.client,
        task_queue=QUEUE,
        workflows=[Waits, Done],
        workflow_runner=UnsandboxedWorkflowRunner(),
    ):
        yield env.client


async def status(client: Client, merchant: str, dispute: str) -> WorkflowExecutionStatus | None:
    return (await client.get_workflow_handle(dispute_id(merchant, dispute)).describe()).status


async def test_only_the_merchants_running_workflows_are_ended(
    client: Client, database_url: str, recorded: Callable[[str, list[str]], None]
) -> None:
    # Ids of their own, as the test server keeps workflows between tests.
    running, closed, none = (f"dp_{uuid.uuid4().hex[:8]}" for _ in range(3))
    recorded(MERCHANT, [running, closed, none])
    recorded(OTHER, [running])
    await client.start_workflow(Waits.run, id=dispute_id(MERCHANT, running), task_queue=QUEUE)
    await client.start_workflow(Waits.run, id=dispute_id(OTHER, running), task_queue=QUEUE)
    await client.start_workflow(Done.run, id=dispute_id(MERCHANT, closed), task_queue=QUEUE)
    # Waited for by its status, not its result: waiting for a result lets the test server skip
    # time, which would time out the workflows left waiting.
    while await status(client, MERCHANT, closed) != WorkflowExecutionStatus.COMPLETED:
        await asyncio.sleep(0.05)

    done = await reset(Settings(merchant=MERCHANT, database_url=database_url), client)

    assert done.workflows == 1
    assert await status(client, MERCHANT, running) == WorkflowExecutionStatus.TERMINATED
    assert await status(client, MERCHANT, closed) == WorkflowExecutionStatus.COMPLETED
    assert await status(client, OTHER, running) == WorkflowExecutionStatus.RUNNING
    history = await client.get_workflow_handle(dispute_id(MERCHANT, running)).fetch_history()
    terminated = [
        e for e in history.events if e.HasField("workflow_execution_terminated_event_attributes")
    ]
    assert terminated[0].workflow_execution_terminated_event_attributes.reason == ENDED
    await client.get_workflow_handle(dispute_id(OTHER, running)).terminate()


async def test_without_temporal_the_runs_are_still_forgotten(
    database_url: str, recorded: Callable[[str, list[str]], None]
) -> None:
    dispute = f"dp_{uuid.uuid4().hex[:8]}"
    recorded(MERCHANT, [dispute])

    done = await reset(Settings(merchant=MERCHANT, database_url=database_url), None)

    assert done.workflows is None
    engine = create_engine(database_url)
    with engine.connect() as conn:
        left = conn.scalar(
            text("SELECT count(*) FROM disputes WHERE tenant_id = :m"), {"m": MERCHANT}
        )
    engine.dispose()
    assert left == 0
