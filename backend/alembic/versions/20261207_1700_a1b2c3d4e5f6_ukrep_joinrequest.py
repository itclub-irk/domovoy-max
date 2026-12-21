"""ukrep_joinrequest

Revision ID: a1b2c3d4e5f6
Revises: f6a7b8c9d0e1
Create Date: 2026-12-07 17:00:00.000000+00:00

Реестр представителей УК и заявки жителей на вступление в домовые чаты:

- `uk_representative` — представители УК: кого бот автоматически добавляет
  (и назначает админом) во все чаты своей УК (привязка через Chat.geo_uk_name).
  is_active=False — убывший, синхронизация вычищает из чатов.
- `join_request` — заявки жителей на вступление в чат дома из лички бота
  (ФИО → основание → адрес → решение оператора в UI).
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "a1b2c3d4e5f6"
down_revision: Union[str, None] = "f6a7b8c9d0e1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "uk_representative",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("uk_name", sa.String(length=255), nullable=False),
        sa.Column("external_user_id", sa.BigInteger(), nullable=False),
        sa.Column("full_name", sa.String(length=255), nullable=True),
        sa.Column("make_admin", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column(
            "added_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("tenant_id", "uk_name", "external_user_id", name="uq_ukrep_tenant_uk_user"),
    )
    op.create_index("ix_ukrep_tenant_uk", "uk_representative", ["tenant_id", "uk_name"])

    op.create_table(
        "join_request",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "tenant_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "bot_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("bots.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("external_user_id", sa.BigInteger(), nullable=False),
        sa.Column("external_chat_id_dm", sa.BigInteger(), nullable=False),
        sa.Column("account_name", sa.String(length=255), nullable=True),
        sa.Column("full_name", sa.String(length=255), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("address", sa.String(length=255), nullable=False),
        sa.Column(
            "matched_chat_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("chats.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column(
            "decided_by_user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("decision_note", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_joinreq_tenant_status", "join_request", ["tenant_id", "status"])
    op.create_index("ix_joinreq_tenant_user", "join_request", ["tenant_id", "external_user_id"])


def downgrade() -> None:
    op.drop_index("ix_joinreq_tenant_user", table_name="join_request")
    op.drop_index("ix_joinreq_tenant_status", table_name="join_request")
    op.drop_table("join_request")
    op.drop_index("ix_ukrep_tenant_uk", table_name="uk_representative")
    op.drop_table("uk_representative")
