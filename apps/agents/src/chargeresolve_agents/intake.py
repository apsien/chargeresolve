"""Polling intake: the merchant's new disputes, found by asking its processor for those
opened since the last poll, the same way for every processor. Until an environment has a
public address for processors' webhooks, this is how disputes come in.

The cursor is the newest dispute's opening time. Each poll reads from that time inclusive
and skips the disputes already recorded, so a dispute opened at the same instant as the
last one seen isn't missed, and none is recorded twice.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from chargeresolve_agents.tools import ToolCaller, call_tool
from chargeresolve_db.models import Dispute, PollCursor

Json = dict[str, Any]


@dataclass(frozen=True)
class Polled:
    new: list[Json]  # the disputes first seen in this poll, as the processor lists them
    since: datetime | None  # where this poll read from; none on the first


async def poll(engine: AsyncEngine, processor: ToolCaller, tenant_id: str, server: str) -> Polled:
    """Records the processor's disputes opened since the cursor that aren't recorded yet,
    and moves the cursor to the newest opening time seen."""
    async with engine.connect() as conn:
        since = await conn.scalar(
            select(PollCursor.opened_at).where(PollCursor.tenant_id == tenant_id)
        )
    arguments = {"created_since": since.isoformat()} if since else {}
    listed = (await call_tool(processor, "list_disputes", arguments))["disputes"]
    new: list[Json] = []
    now = datetime.now(UTC)
    async with engine.begin() as conn:
        known = set(
            (
                await conn.scalars(
                    select(Dispute.dispute_id).where(
                        Dispute.tenant_id == tenant_id,
                        Dispute.dispute_id.in_([d["dispute_id"] for d in listed]),
                    )
                )
            ).all()
        )
        for d in listed:
            if d["dispute_id"] in known:
                continue
            await conn.execute(
                insert(Dispute)
                .values(
                    tenant_id=tenant_id,
                    dispute_id=d["dispute_id"],
                    processor=server,
                    reason_code=d["reason_code"],
                    amount=d["amount"],
                    opened_at=datetime.fromisoformat(d["opened_at"]),
                    evidence_due_by=datetime.fromisoformat(d["evidence_due_by"]),
                    first_seen_at=now,
                )
                .on_conflict_do_nothing()
            )
            new.append(d)
        newest = max([datetime.fromisoformat(d["opened_at"]) for d in listed], default=since)
        if newest is not None:
            await conn.execute(
                insert(PollCursor)
                .values(tenant_id=tenant_id, opened_at=newest, polled_at=now)
                .on_conflict_do_update(
                    index_elements=["tenant_id"], set_={"opened_at": newest, "polled_at": now}
                )
            )
    return Polled(new, since)


async def recorded(engine: AsyncEngine, tenant_id: str) -> list[Json]:
    """The merchant's recorded disputes, oldest first."""
    table = Dispute.__table__
    async with engine.connect() as conn:
        rows = await conn.execute(
            select(table)
            .where(table.c.tenant_id == tenant_id)
            .order_by(table.c.opened_at, table.c.dispute_id)
        )
        return [dict(row._mapping) for row in rows]
