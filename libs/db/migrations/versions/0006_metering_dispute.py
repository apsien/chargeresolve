"""The dispute each model call served, for the budget per dispute.

- metering.dispute_id: the dispute, or none for calls that serve no dispute; indexed with
  the tenant, since the gateway sums a dispute's spend before each of its calls.

Revision ID: 0006
Revises: 0005
Create Date: 2026-11-27
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("metering", sa.Column("dispute_id", sa.String(), nullable=True))
    op.create_index("ix_metering_tenant_id_dispute_id", "metering", ["tenant_id", "dispute_id"])


def downgrade() -> None:
    op.drop_index("ix_metering_tenant_id_dispute_id", table_name="metering")
    op.drop_column("metering", "dispute_id")
