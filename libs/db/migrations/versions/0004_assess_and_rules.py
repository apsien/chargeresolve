"""Fight or accept on decisions, the networks' rules for retrieval, and the system tenant.

- decisions gains `recommendation` (fight, accept, or none when the round was incomplete)
  and `assessment` (the reason, its sources, and whether the rules alone decided).
- rule_chunks: the networks' rules (config/rules/networks/), one row per section, with its
  embedding (pgvector) and its words (Postgres full-text search).
- The system tenant `chargeresolve`, which the rules' embeddings are billed to: a row in
  merchants, since metering's tenant_id refers to it.

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-26
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("decisions", sa.Column("recommendation", sa.String(), nullable=True))
    op.add_column(
        "decisions",
        sa.Column("assessment", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute(
        """
        CREATE TABLE rule_chunks (
            id varchar PRIMARY KEY,
            document varchar NOT NULL,
            heading varchar NOT NULL,
            text text NOT NULL,
            embedding vector(1024),
            words tsvector GENERATED ALWAYS AS (
                to_tsvector('english', heading || ' ' || text)
            ) STORED,
            created_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute("CREATE INDEX ix_rule_chunks_words ON rule_chunks USING gin (words)")
    op.execute(
        "INSERT INTO merchants (id, name) VALUES ('chargeresolve', 'ChargeResolve (system)') "
        "ON CONFLICT (id) DO NOTHING"
    )


def downgrade() -> None:
    op.execute("DROP TABLE rule_chunks")
    op.drop_column("decisions", "assessment")
    op.drop_column("decisions", "recommendation")
