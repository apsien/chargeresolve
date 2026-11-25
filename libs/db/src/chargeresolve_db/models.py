"""ChargeResolve's own tables. Every merchant-owned row carries tenant_id: the merchant is
the tenant.

Status-like columns are plain strings validated in application code, so adding a value
does not need a migration.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    MetaData,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(primary_key=True, default=uuid.uuid4)


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


class Merchant(Base):
    """A store whose disputes ChargeResolve answers (config/merchants/<id>/)."""

    __tablename__ = "merchants"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    name: Mapped[str]
    created_at: Mapped[datetime] = _created_at()


class Metering(Base):
    """One row per model gateway call, written by the gateway.

    Records the model that finally answered (or the last one tried), every attempt along
    the way, and the tokens and cost billed. conversation_id has no foreign key: the
    gateway also serves calls outside any one piece of work (evals, smoke tests).
    """

    __tablename__ = "metering"
    __table_args__ = (Index("ix_metering_tenant_id_created_at", "tenant_id", "created_at"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = mapped_column(ForeignKey("merchants.id"))
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    route: Mapped[str]
    platform: Mapped[str]
    model: Mapped[str]
    outcome: Mapped[str]
    attempts: Mapped[int]
    fallback_path: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default="[]")
    input_tokens: Mapped[int]
    output_tokens: Mapped[int]
    cache_creation_input_tokens: Mapped[int]
    cache_read_input_tokens: Mapped[int]
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    latency_ms: Mapped[int]
    ttft_ms: Mapped[int | None]
    provider_request_id: Mapped[str | None]
    trace_id: Mapped[str | None]
    created_at: Mapped[datetime] = _created_at()


class DisputeRun(Base):
    """One run of the dispute graph: one round's draft, from the start to approval and its
    submission, or until it is dropped. Each run has its own checkpoint thread
    (`<dispute_id>:<run>`), so a new draft never picks up an earlier run's state. The
    submission's idempotency key is `<dispute_id>:<round>`, so a round is submitted at most
    once however many runs it takes.

    status: running, awaiting_approval, submitted, dropped, or failed.
    """

    __tablename__ = "dispute_runs"
    __table_args__ = (UniqueConstraint("tenant_id", "dispute_id", "run"),)

    thread_id: Mapped[str] = mapped_column(String, primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("merchants.id"))
    dispute_id: Mapped[str]
    round: Mapped[int]
    run: Mapped[int]
    status: Mapped[str]
    outcome: Mapped[str | None]  # the issuer's decision once submitted: won or lost
    created_at: Mapped[datetime] = _created_at()
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
