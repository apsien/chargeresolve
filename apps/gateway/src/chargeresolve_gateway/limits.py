"""Budgets and rate limits per tenant, checked before each call.

Budgets: what a tenant has spent today and this month (UTC) is read from the metering table,
so it counts every call the gateway made for it, from any caller. A call that names a dispute
is also checked against the budget per dispute: everything spent on calls naming it, read
from the metering table before each such call. Past a soft limit a
warning is logged, once per period; at a hard limit calls are refused (`budget_exceeded`)
until the period ends. A call that starts under the limit may take the spend a little past
it. If the spend can't be read, the call goes ahead (logged). The spend is read at most every
SPEND_MAX_AGE_S seconds per tenant (summing a month's metering on every call grew with
traffic), so calls in those seconds may also take it a little past a limit.

Rate limits: calls per minute per tenant, as fixed one-minute windows in Redis. If Redis is
unavailable, calls go ahead (logged), as with the chat endpoint's limits.
"""

import logging
import time
import weakref
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Protocol

import redis.asyncio as redis
from opentelemetry.metrics import CallbackOptions, Observation
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from chargeresolve_db.models import Metering
from chargeresolve_gateway.config import Budget, Budgets, TenantSettings
from chargeresolve_telemetry import METER

logger = logging.getLogger(__name__)

SPEND_MAX_AGE_S = 5.0


class LimitReached(Exception):
    def __init__(self, message: str, kind: str, limit: str):
        super().__init__(message)
        self.kind = kind  # budget_exceeded or rate_limited
        self.limit = limit  # daily, monthly, dispute (the budget per dispute), or rate


class Spend(Protocol):
    async def since(
        self, tenant_id: str, day: datetime, month: datetime
    ) -> tuple[Decimal, Decimal]:
        """What the tenant spent since the start of the day and of the month."""
        ...

    async def on_dispute(self, tenant_id: str, dispute_id: str) -> Decimal:
        """What the tenant spent on calls naming the dispute."""
        ...


class MeteredSpend:
    def __init__(self, engine: AsyncEngine):
        self._sessions = async_sessionmaker(engine)

    async def since(
        self, tenant_id: str, day: datetime, month: datetime
    ) -> tuple[Decimal, Decimal]:
        query = select(
            func.coalesce(func.sum(Metering.cost_usd).filter(Metering.created_at >= day), 0),
            func.coalesce(func.sum(Metering.cost_usd), 0),
        ).where(Metering.tenant_id == tenant_id, Metering.created_at >= month)
        async with self._sessions() as session:
            daily, monthly = (await session.execute(query)).one()
        return Decimal(daily), Decimal(monthly)

    async def on_dispute(self, tenant_id: str, dispute_id: str) -> Decimal:
        query = select(func.coalesce(func.sum(Metering.cost_usd), 0)).where(
            Metering.tenant_id == tenant_id, Metering.dispute_id == dispute_id
        )
        async with self._sessions() as session:
            return Decimal((await session.execute(query)).scalar_one())


class BudgetGuard:
    def __init__(
        self,
        spend: Spend,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        clock: Callable[[], float] = time.monotonic,
    ):
        self._spend = spend
        self._now = now
        self._clock = clock
        # tenant -> (when it was read, the day it was read for, daily, monthly)
        self._read: dict[str, tuple[float, datetime, Decimal, Decimal]] = {}
        self._warned: set[tuple[str, str, str]] = set()  # (tenant, period, period start)
        # (tenant, period) -> the share of its hard budget spent, at the last check.
        self.used: dict[tuple[str, str], float] = {}
        _guards.add(self)

    async def check(
        self, tenant_id: str, settings: TenantSettings, dispute_id: str | None = None
    ) -> None:
        """Raises LimitReached at a hard limit."""
        budgets = settings.budgets
        if budgets == Budgets():
            return  # none set
        if dispute_id is not None and budgets.per_dispute != Budget():
            await self._check_dispute(tenant_id, dispute_id, budgets.per_dispute)
        now = self._now()
        day = now.replace(hour=0, minute=0, second=0, microsecond=0)
        month = day.replace(day=1)
        read = self._read.get(tenant_id)
        if read is not None and read[1] == day and self._clock() - read[0] < SPEND_MAX_AGE_S:
            daily, monthly = read[2], read[3]
        else:
            try:
                daily, monthly = await self._spend.since(tenant_id, day, month)
            except Exception:
                logger.exception("Couldn't read %s's spend; allowing the call", tenant_id)
                return
            self._read[tenant_id] = (self._clock(), day, daily, monthly)
        self._against(tenant_id, "daily", day, daily, budgets.daily)
        self._against(tenant_id, "monthly", month, monthly, budgets.monthly)

    async def _check_dispute(self, tenant_id: str, dispute_id: str, budget: Budget) -> None:
        try:
            spent = await self._spend.on_dispute(tenant_id, dispute_id)
        except Exception:
            logger.exception("Couldn't read %s's spend on %s; allowing", tenant_id, dispute_id)
            return
        if budget.hard_usd is not None and spent >= budget.hard_usd:
            raise LimitReached(
                f"{tenant_id}'s budget of ${budget.hard_usd} for dispute {dispute_id} is used "
                f"up (${spent:.2f} spent)",
                "budget_exceeded",
                "dispute",
            )
        key = (tenant_id, f"dispute {dispute_id}", "")
        if budget.soft_usd is not None and spent >= budget.soft_usd and key not in self._warned:
            self._warned.add(key)
            logger.warning(
                "%s has spent $%.2f on dispute %s, past its soft budget of $%s",
                tenant_id,
                spent,
                dispute_id,
                budget.soft_usd,
            )

    def _against(
        self, tenant_id: str, period: str, start: datetime, spent: Decimal, budget: Budget
    ) -> None:
        if budget.hard_usd is not None:
            self.used[(tenant_id, period)] = float(spent / budget.hard_usd)
        if budget.hard_usd is not None and spent >= budget.hard_usd:
            raise LimitReached(
                f"{tenant_id}'s {period} budget of ${budget.hard_usd} is used up "
                f"(${spent:.2f} spent)",
                "budget_exceeded",
                period,
            )
        key = (tenant_id, period, start.isoformat())
        if budget.soft_usd is not None and spent >= budget.soft_usd and key not in self._warned:
            self._warned.add(key)
            logger.warning(
                "%s has spent $%.2f of its %s soft budget of $%s",
                tenant_id,
                spent,
                period,
                budget.soft_usd,
            )


_guards: "weakref.WeakSet[BudgetGuard]" = weakref.WeakSet()


def _used(options: CallbackOptions) -> Iterable[Observation]:
    for guard in list(_guards):
        for (tenant_id, period), share in list(guard.used.items()):
            yield Observation(share, {"tenant": tenant_id, "period": period})


METER.create_observable_gauge(
    "llm.budget_used",
    [_used],
    unit="1",
    description="The share of each tenant's hard budget spent (daily, monthly), when last checked",
)


class RateLimiter(Protocol):
    async def allow(self, tenant_id: str, per_minute: int) -> bool: ...


class RedisRateLimiter:
    def __init__(self, client: redis.Redis, prefix: str = "gateway:"):
        self._client = client
        self._prefix = prefix

    async def allow(self, tenant_id: str, per_minute: int) -> bool:
        name = f"{self._prefix}rate:{tenant_id}:{int(time.time()) // 60}"
        try:
            async with self._client.pipeline(transaction=True) as pipe:
                pipe.incr(name)
                pipe.expire(name, 60)
                count, _ = await pipe.execute()
        except redis.RedisError:
            logger.warning("Rate limit check failed; allowing %s", tenant_id, exc_info=True)
            return True
        return int(count) <= per_minute
