"""unblock_request_table

Revision ID: d2a39e1b5f47
Revises: c8b4f72a1e93
Create Date: 2026-06-01 16:00:00.000000+00:00

Таблица `unblock_request` — заявки на разблокировку от жильцов через ЛС бота.
Жилец, замьюченный за мат в групповом чате, пишет боту в личку ключевую фразу
("разблок", "unmute", "сними мут" и т.п.) — бот создаёт заявку, админ УК
принимает решение через UI.

Связь с `mute_state` (CASCADE): если мут удалён — заявки уходят следом.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID


revision: str = "d2a39e1b5f47"
down_revision: Union[str, None] = "c8b4f72a1e93"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "unblock_request",
        sa.Column("id", UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", UUID(as_uuid=True), nullable=False),
        sa.Column("mute_state_id", UUID(as_uuid=True), nullable=False),
        sa.Column("external_user_id", sa.BigInteger(), nullable=False),
        sa.Column("external_chat_id_dm", sa.BigInteger(), nullable=False),
        sa.Column("requester_name", sa.String(length=255), nullable=True),
        sa.Column("requester_username", sa.String(length=64), nullable=True),
        sa.Column("message_text", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("decided_by_user_id", UUID(as_uuid=True), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["mute_state_id"], ["mute_state.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["decided_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_unblock_tenant_status", "unblock_request", ["tenant_id", "status"])
    op.create_index(
        "ix_unblock_tenant_user_created",
        "unblock_request",
        ["tenant_id", "external_user_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_unblock_tenant_user_created", table_name="unblock_request")
    op.drop_index("ix_unblock_tenant_status", table_name="unblock_request")
    op.drop_table("unblock_request")
