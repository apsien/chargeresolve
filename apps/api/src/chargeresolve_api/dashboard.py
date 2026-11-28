"""The dashboard's figures for a merchant over the last `days` (supervisors), from
ChargeResolve's own records: the disputes by their latest run's status, the decisions by
action and by who made them, the issuer's outcomes, the money recovered, the model cost per
dispute, and how long analysts take to decide."""

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from statistics import median
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncEngine

from chargeresolve_db.models import Decision, Dispute, DisputeRun, Metering

Json = dict[str, Any]


def decider(decided_by: str) -> str:
    """The kind of decider: the policy (`policy:<rule>`), the deadline, or an analyst."""
    if decided_by.startswith("policy:"):
        return "policy"
    return "deadline" if decided_by == "deadline" else "analyst"


def amount(text: str) -> Decimal:
    """A dispute's amount as the processor shows it ("84.00 USD"), in its currency."""
    try:
        return Decimal(text.split()[0])
    except (IndexError, InvalidOperation):
        return Decimal(0)


async def figures(engine: AsyncEngine, merchant: str, days: int, now: datetime) -> Json:
    since = now - timedelta(days=days)
    runs = DisputeRun.__table__
    async with engine.connect() as conn:
        latest = (
            select(runs.c.dispute_id, runs.c.status, runs.c.outcome)
            .where(runs.c.tenant_id == merchant)
            .order_by(runs.c.dispute_id, runs.c.round.desc(), runs.c.run.desc())
            .ext(distinct_on(runs.c.dispute_id))
        )
        statuses: dict[str, int] = {}
        outcomes = {"won": 0, "lost": 0}
        won: list[str] = []
        for dispute_id, status, outcome in await conn.execute(latest):
            statuses[status] = statuses.get(status, 0) + 1
            if outcome in outcomes:
                outcomes[outcome] += 1
            if outcome == "won":
                won.append(dispute_id)
        decided = await conn.execute(
            select(Decision.decision, Decision.decided_by, Decision.waited_s)
            .join(DisputeRun, DisputeRun.thread_id == Decision.thread_id)
            .where(DisputeRun.tenant_id == merchant, Decision.decided_at >= since)
        )
        by_action: dict[str, int] = {}
        by_decider: dict[str, int] = {}
        waits: list[int] = []
        for decision, decided_by, waited_s in decided:
            by_action[decision] = by_action.get(decision, 0) + 1
            kind = decider(decided_by)
            by_decider[kind] = by_decider.get(kind, 0) + 1
            if kind == "analyst" and waited_s is not None:
                waits.append(waited_s)
        amounts = await conn.execute(
            select(Dispute.amount).where(
                Dispute.tenant_id == merchant, Dispute.dispute_id.in_(won or [""])
            )
        )
        recovered = sum((amount(a) for (a,) in amounts), Decimal(0))
        cost = await conn.execute(
            select(Metering.dispute_id, func.sum(Metering.cost_usd))
            .where(Metering.tenant_id == merchant, Metering.created_at >= since)
            .where(Metering.dispute_id.is_not(None))
            .group_by(Metering.dispute_id)
        )
        costs = [Decimal(total or 0) for _, total in cost]
    return {
        "days": days,
        "disputes_by_status": statuses,
        "decisions_by_action": by_action,
        "decisions_by_decider": by_decider,
        "outcomes": outcomes,
        "recovered": str(recovered),
        "cost_per_dispute": str(sum(costs, Decimal(0)) / len(costs)) if costs else "0",
        "disputes_costed": len(costs),
        "decision_wait_s": {
            "decisions": len(waits),
            "median": median(waits) if waits else None,
            "mean": round(sum(waits) / len(waits)) if waits else None,
        },
    }
