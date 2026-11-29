"""The worker's metrics: rounds by how they ended, decisions by decider, expiries, activity
failures (refusals aren't), and the approval gauges read from the database."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import create_async_engine
from temporalio.exceptions import ApplicationError
from temporalio.testing import ActivityEnvironment
from temporalio.worker import ActivityInboundInterceptor, ExecuteActivityInput

from chargeresolve_agents.rounds import RunView
from chargeresolve_agents.workflow import REFUSED
from chargeresolve_worker import metrics as worker_metrics
from chargeresolve_worker.metrics import CountFailures, Gauges

pytestmark = pytest.mark.anyio

Points = Callable[[str], list[tuple[dict[str, Any], float]]]
ALEMBIC_INI = Path(__file__).parents[3] / "libs" / "db" / "alembic.ini"
TENANT = "larkfield-outdoor"
NOW = datetime(2026, 11, 29, 12, tzinfo=UTC)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def view(status: str, by: str = "assessor") -> RunView:
    return RunView("dp_0001", "t", 1, 1, status, {"assessment": {"by": by}})


def test_a_rounds_start_is_counted_by_how_it_ended(metrics: Points) -> None:
    worker_metrics.round_started(TENANT, view("awaiting_approval"))
    worker_metrics.round_started(TENANT, view("awaiting_approval", by="incomplete"))
    worker_metrics.round_started(TENANT, view("submitted"))
    worker_metrics.round_started(TENANT, view("accepted"))
    worker_metrics.round_refused(TENANT)

    ended = sorted(a["ended"] for a, _ in metrics("chargeresolve.rounds"))
    assert ended == ["accepted", "awaiting_approval", "incomplete", "refused", "submitted"]
    assert sorted((a["action"], a["decider"]) for a, _ in metrics("chargeresolve.decisions")) == [
        ("accept", "policy"),
        ("approve", "policy"),
    ]


def test_decisions_by_analysts_and_expiries_by_the_deadline(metrics: Points) -> None:
    worker_metrics.decided(TENANT, "edit")
    worker_metrics.settled(
        TENANT,
        [
            "larkfield-outdoor:dp_0001:run-1: expired: the deadline passed",
            "larkfield-outdoor:dp_0002:run-1: failed: it stopped before any decision",
        ],
    )

    assert metrics("chargeresolve.runs_expired") == [({"tenant": TENANT}, 1)]
    assert sorted((a["action"], a["decider"]) for a, _ in metrics("chargeresolve.decisions")) == [
        ("edit", "analyst"),
        ("expire", "deadline"),
    ]


class Raises(ActivityInboundInterceptor):
    def __init__(self, error: Exception):
        self._error = error

    async def execute_activity(self, input: ExecuteActivityInput) -> Any:
        raise self._error


async def run_through(error: Exception) -> None:
    counting = CountFailures().intercept_activity(Raises(error))
    with pytest.raises(type(error)):
        await ActivityEnvironment().run(counting.execute_activity, None)


async def test_failed_activities_are_counted_and_refusals_are_not(metrics: Points) -> None:
    await run_through(RuntimeError("the processor is down"))
    await run_through(ApplicationError("not awaiting approval", type=REFUSED))

    assert metrics("chargeresolve.activity_failures") == [({"activity": "unknown"}, 1)]


@pytest.fixture(scope="module")
def database_url(make_database: Callable[[str], str]) -> str:
    url = make_database("chargeresolve_worker_metrics_test")
    config = Config(ALEMBIC_INI)
    config.attributes["database_url"] = url
    command.upgrade(config, "head")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO merchants (id, name) VALUES (:m, 'L')"), {"m": TENANT})
        # dp_1: due in 10 hours; dp_2: in 3 days; dp_3: past; dp_4: due soon but submitted.
        for dispute, due, status in [
            ("dp_1", NOW + timedelta(hours=10), "awaiting_approval"),
            ("dp_2", NOW + timedelta(days=3), "awaiting_approval"),
            ("dp_3", NOW - timedelta(hours=1), "awaiting_approval"),
            ("dp_4", NOW + timedelta(hours=5), "submitted"),
        ]:
            conn.execute(
                text(
                    "INSERT INTO disputes (tenant_id, dispute_id, processor, reason_code, amount,"
                    " opened_at, evidence_due_by) VALUES (:m, :d, 'processor', 'fraudulent',"
                    " '78.10 USD', :o, :due)"
                ),
                {"m": TENANT, "d": dispute, "o": NOW - timedelta(days=20), "due": due},
            )
            conn.execute(
                text(
                    "INSERT INTO dispute_runs (thread_id, tenant_id, dispute_id, round, run,"
                    " status, version) VALUES (:t, :m, :d, 1, 1, :s, 'test')"
                ),
                {"t": f"{TENANT}:{dispute}:run-1", "m": TENANT, "d": dispute, "s": status},
            )
    engine.dispose()
    return url


async def test_the_gauges_count_runs_awaiting_approval_and_those_due_within_a_day(
    database_url: str, metrics: Points
) -> None:
    engine = create_async_engine(database_url)
    try:
        gauges = Gauges({TENANT: engine})
        await gauges.read(NOW)
    finally:
        await engine.dispose()

    assert metrics("chargeresolve.awaiting_approval") == [({"tenant": TENANT}, 3)]
    assert metrics("chargeresolve.deadline_near") == [({"tenant": TENANT}, 1)]
