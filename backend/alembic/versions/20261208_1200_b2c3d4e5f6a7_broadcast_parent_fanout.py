"""broadcast_parent_fanout

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-12-08 12:00:00.000000+00:00

Сегментная рассылка при нескольких активных ботах тенанта раньше требовала
явного `bot_id` (400 без него). Теперь одна логическая рассылка порождает
per-bot дочерние рассылки: `broadcast.parent_id` — ссылка ребёнка на
родителя. У родителя доставок нет, он не исполняется планировщиком, а его
статус агрегируется по детям.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "b2c3d4e5f6a7"
down_revision: Union[str, None] = "b7c8d9e0f1a2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "broadcast",
        sa.Column("parent_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_broadcast_parent_id",
        "broadcast",
        "broadcast",
        ["parent_id"],
        ["id"],
        ondelete="CASCADE",
    )
    op.create_index("ix_broadcast_parent_id", "broadcast", ["parent_id"])


def downgrade() -> None:
    op.drop_index("ix_broadcast_parent_id", table_name="broadcast")
    op.drop_constraint("fk_broadcast_parent_id", "broadcast", type_="foreignkey")
    op.drop_column("broadcast", "parent_id")
