"""Polling intake: the disputes found by polling each merchant's processor, and each
merchant's cursor.

- disputes: one row per dispute, recorded when first seen (merchant, processor, reason,
  amount, opening time, deadline).
- poll_cursors: per merchant, the newest dispute's opening time, read from inclusively by
  the next poll.

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-27
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "disputes",
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("dispute_id", sa.String(), nullable=False),
        sa.Column("processor", sa.String(), nullable=False),
        sa.Column("reason_code", sa.String(), nullable=False),
        sa.Column("amount", sa.String(), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("evidence_due_by", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["merchants.id"], name=op.f("fk_disputes_tenant_id_merchants")
        ),
        sa.PrimaryKeyConstraint("tenant_id", "dispute_id", name=op.f("pk_disputes")),
    )
    op.create_table(
        "poll_cursors",
        sa.Column("tenant_id", sa.String(), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("polled_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["merchants.id"], name=op.f("fk_poll_cursors_tenant_id_merchants")
        ),
        sa.PrimaryKeyConstraint("tenant_id", name=op.f("pk_poll_cursors")),
    )


def downgrade() -> None:
    op.drop_table("poll_cursors")
    op.drop_table("disputes")
