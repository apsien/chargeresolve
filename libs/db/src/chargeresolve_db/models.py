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
    dispute_id names the dispute the call served, for the budget per dispute; none for
    calls that serve no dispute (retrieval, evals).
    """

    __tablename__ = "metering"
    __table_args__ = (
        Index("ix_metering_tenant_id_created_at", "tenant_id", "created_at"),
        Index("ix_metering_tenant_id_dispute_id", "tenant_id", "dispute_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    tenant_id: Mapped[str] = mapped_column(ForeignKey("merchants.id"))
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    dispute_id: Mapped[str | None]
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
    (`<merchant>:<dispute_id>:run-<n>`), so a new draft never picks up an earlier run's
    state. The submission's idempotency key is `<dispute_id>:round-<n>`, so a round is
    submitted at most once however many runs it takes.

    status: running, awaiting_approval, submitted, accepted, dropped, failed, or expired.
    status_changed_at is also touched after each step of the graph, so a slow but live run
    isn't taken for a crashed one. version is the commit the run ran with.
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
    status_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[str | None]


class Decision(Base):
    """One decision on a run: the audit record of what was decided, by whom, and what was
    sent. Written before the processor is called, with answer empty, and completed with the
    processor's answer after; code fills an empty answer once and changes nothing else.

    decision: approve, edit, drop, accept, or fight.
    decided_by: the analyst's name, policy:<rule>, or deadline.
    recommendation: fight or accept, as recommended to the analyst; none when the round was
    incomplete. assessment: {reason, sources, by: rules | assessor}, so overrides can be
    counted.
    answer: empty while the processor is called; answered, none_needed, not_sent, or
    closed_elsewhere. Text that may quote a customer is masked.
    """

    __tablename__ = "decisions"
    __table_args__ = (Index("ix_decisions_thread_id_decided_at", "thread_id", "decided_at"),)

    id: Mapped[uuid.UUID] = _uuid_pk()
    thread_id: Mapped[str] = mapped_column(ForeignKey("dispute_runs.thread_id"))
    decision: Mapped[str]
    decided_by: Mapped[str]
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    waited_s: Mapped[int | None]
    reason: Mapped[str | None]
    fields: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    draft_fields: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    review: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    edited_fields: Mapped[list[str] | None] = mapped_column(JSONB)
    warnings: Mapped[list[str] | None] = mapped_column(JSONB)
    idempotency_key: Mapped[str | None]
    answer: Mapped[str | None]
    processor_answer: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recommendation: Mapped[str | None]
    assessment: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class Dispute(Base):
    """A dispute found by polling the merchant's processor (`chargeresolve poll`), recorded
    once, when first seen. The processor stays the source of its status; this is the
    merchant's list of disputes to answer, the same for every processor."""

    __tablename__ = "disputes"

    tenant_id: Mapped[str] = mapped_column(ForeignKey("merchants.id"), primary_key=True)
    dispute_id: Mapped[str] = mapped_column(String, primary_key=True)
    processor: Mapped[str]  # the processor's server: processor (simulated) or stripe
    reason_code: Mapped[str]
    amount: Mapped[str]  # as the processor shows it: "84.00 USD"
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    evidence_due_by: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    first_seen_at: Mapped[datetime] = _created_at()


class PollCursor(Base):
    """Where the merchant's last poll got to: the newest dispute's opening time. The next
    poll reads from that time inclusive and skips the disputes already recorded, so a
    dispute opened at the same instant isn't missed."""

    __tablename__ = "poll_cursors"

    tenant_id: Mapped[str] = mapped_column(ForeignKey("merchants.id"), primary_key=True)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    polled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
