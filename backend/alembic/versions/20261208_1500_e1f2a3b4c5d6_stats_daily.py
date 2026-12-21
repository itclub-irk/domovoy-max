"""stats_daily

Revision ID: e1f2a3b4c5d6
Revises: d9e0f1a2b3c4
Create Date: 2026-12-08 15:00:00.000000+00:00

Ежедневные снапшоты аналитики (M1 «Аналитика и дашборд»): одна строка —
метрика тенанта за день. Уникальность — по (tenant_id, date, scope, metric,
dims_hash); `dims_hash` — md5 канонического JSON разреза, потому что JSONB
не даёт детерминированного порядка ключей.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "e1f2a3b4c5d6"
down_revision: Union[str, None] = "d9e0f1a2b3c4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "stats_daily",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("date", sa.Date(), nullable=False),
        sa.Column("scope", sa.String(length=16), nullable=False, server_default="tenant"),
        sa.Column(
            "dims",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("dims_hash", sa.String(length=32), nullable=False),
        sa.Column("metric", sa.String(length=64), nullable=False),
        sa.Column("value", sa.Numeric(precision=18, scale=4), nullable=False, server_default="0"),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "tenant_id",
            "date",
            "scope",
            "metric",
            "dims_hash",
            name="uq_stats_daily",
        ),
    )
    op.create_index(
        "ix_stats_daily_tenant_date", "stats_daily", ["tenant_id", "date"], unique=False
    )
    op.create_index(
        "ix_stats_daily_tenant_metric_date",
        "stats_daily",
        ["tenant_id", "metric", "date"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_stats_daily_tenant_metric_date", table_name="stats_daily")
    op.drop_index("ix_stats_daily_tenant_date", table_name="stats_daily")
    op.drop_table("stats_daily")
