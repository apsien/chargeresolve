"""The worker's metrics (DESIGN.md section 11), beside the gateway's llm.* and the MCP
client's mcp.*. In Prometheus a counter gains `_total`: chargeresolve_rounds_total.

chargeresolve.rounds            rounds started, by tenant and how the start ended: the run's
                                status (awaiting_approval; submitted or accepted by the
                                merchant's policy; failed), incomplete (awaiting approval with
                                evidence missing), or refused (a model call over a limit)
chargeresolve.decisions         decisions on runs, by tenant, action, and decider: analyst,
                                policy, or deadline (a run expired)
chargeresolve.runs_expired      runs expired at the deadline while awaiting approval, by tenant
chargeresolve.activity_failures activities that failed, by activity; refusals (a round or tool
                                refused, a model call over a limit) are outcomes, not failures
chargeresolve.awaiting_approval runs awaiting approval now, by tenant
chargeresolve.deadline_near     of those, the ones whose dispute's deadline is under 24 hours
                                away, by tenant

The last two are gauges: the worker reads them from the database every minute (`Gauges`),
and reports the last reading.
"""

import asyncio
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from opentelemetry.metrics import CallbackOptions, Observation
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine
from temporalio import activity
from temporalio.exceptions import ApplicationError
from temporalio.worker import (
    ActivityInboundInterceptor,
    ExecuteActivityInput,
    Interceptor,
)

import chargeresolve_telemetry as telemetry
from chargeresolve_agents.rounds import RunView
from chargeresolve_agents.workflow import MODEL_REFUSED, REFUSED
from chargeresolve_db.models import Dispute, DisputeRun

log = logging.getLogger(__name__)
METER = telemetry.METER
NEAR = timedelta(hours=24)
READ_EVERY_S = 60

ROUNDS = METER.create_counter("chargeresolve.rounds", description="Rounds started, by how")
DECISIONS = METER.create_counter("chargeresolve.decisions", description="Decisions on runs")
RUNS_EXPIRED = METER.create_counter(
    "chargeresolve.runs_expired", description="Runs expired at the deadline awaiting approval"
)
ACTIVITY_FAILURES = METER.create_counter(
    "chargeresolve.activity_failures", description="Activities that failed, by activity"
)


def round_started(tenant: str, view: RunView) -> None:
    """A round's start, and the policy's decision when it made one."""
    incomplete = (view.state.get("assessment") or {}).get("by") == "incomplete"
    ended = "incomplete" if incomplete and view.status == "awaiting_approval" else view.status
    ROUNDS.add(1, {"tenant": tenant, "ended": ended})
    if view.status in ("submitted", "accepted"):  # decided by the merchant's policy
        action = "approve" if view.status == "submitted" else "accept"
        DECISIONS.add(1, {"tenant": tenant, "action": action, "decider": "policy"})


def round_refused(tenant: str) -> None:
    ROUNDS.add(1, {"tenant": tenant, "ended": "refused"})


def decided(tenant: str, action: str) -> None:
    """An analyst's decision, through the dispute's workflow."""
    DECISIONS.add(1, {"tenant": tenant, "action": action, "decider": "analyst"})


def settled(tenant: str, changes: Iterable[str]) -> None:
    """The runs settle() expired: their lines read `<thread_id>: expired: …`."""
    for change in changes:
        if ": expired:" in change:
            RUNS_EXPIRED.add(1, {"tenant": tenant})
            DECISIONS.add(1, {"tenant": tenant, "action": "expire", "decider": "deadline"})


class CountFailures(Interceptor):
    """Counts each activity that fails (chargeresolve.activity_failures); refusals aren't
    failures. Each attempt that fails counts, as each is retried."""

    def intercept_activity(self, next: ActivityInboundInterceptor) -> ActivityInboundInterceptor:
        return _Counting(next)


class _Counting(ActivityInboundInterceptor):
    async def execute_activity(self, input: ExecuteActivityInput) -> Any:
        try:
            return await super().execute_activity(input)
        except ApplicationError as exc:
            if exc.type not in (REFUSED, MODEL_REFUSED):
                _failed()
            raise
        except Exception:
            _failed()
            raise


def _failed() -> None:
    ACTIVITY_FAILURES.add(1, {"activity": activity.info().activity_type})


@dataclass(frozen=True)
class Reading:
    awaiting: int
    near: int


class Gauges:
    """chargeresolve.awaiting_approval and chargeresolve.deadline_near: read from each
    merchant's database every minute (`run`), and reported from the last reading."""

    def __init__(self, engines: Mapping[str, AsyncEngine]):
        self._engines = engines
        self.readings: dict[str, Reading] = {}
        METER.create_observable_gauge(
            "chargeresolve.awaiting_approval",
            [self._awaiting],
            description="Runs awaiting approval now",
        )
        METER.create_observable_gauge(
            "chargeresolve.deadline_near",
            [self._near],
            description="Runs awaiting approval whose deadline is under 24 hours away",
        )

    async def read(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        for tenant, engine in self._engines.items():
            self.readings[tenant] = await read(engine, tenant, now)

    async def run(self) -> None:
        """Reads every minute until cancelled; a failed reading keeps the last one."""
        while True:
            try:
                await self.read()
            except Exception:
                log.warning("Couldn't read the approval gauges", exc_info=True)
            await asyncio.sleep(READ_EVERY_S)

    def _awaiting(self, _: CallbackOptions) -> Iterable[Observation]:
        for tenant, reading in list(self.readings.items()):
            yield Observation(reading.awaiting, {"tenant": tenant})

    def _near(self, _: CallbackOptions) -> Iterable[Observation]:
        for tenant, reading in list(self.readings.items()):
            yield Observation(reading.near, {"tenant": tenant})


async def read(engine: AsyncEngine, tenant: str, now: datetime) -> Reading:
    """The tenant's runs awaiting approval, and of those, the ones whose dispute's deadline
    (as polling recorded it) is under 24 hours away and not yet past."""
    awaiting = (DisputeRun.tenant_id == tenant) & (DisputeRun.status == "awaiting_approval")
    near = (
        select(func.count())
        .select_from(DisputeRun)
        .join(
            Dispute,
            (Dispute.tenant_id == DisputeRun.tenant_id)
            & (Dispute.dispute_id == DisputeRun.dispute_id),
        )
        .where(awaiting, Dispute.evidence_due_by > now, Dispute.evidence_due_by <= now + NEAR)
    )
    async with engine.connect() as conn:
        count = await conn.scalar(select(func.count()).select_from(DisputeRun).where(awaiting))
        close = await conn.scalar(near)
    return Reading(int(count or 0), int(close or 0))
