"""geo_joinspam_whitelist

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-01 21:00:00.000000+00:00

Гео-реестр, группы чатов, региональный whitelist и антискам-детектор.

- `chats.geo_*` (nullable) — гео-привязка для таргетинга рассылок; заполняется
  импортом реестра заказчика или ручной разметкой. Существующие чаты получают
  NULL → поведение не меняется.
- `chat_group` + `chat_group_link` — произвольные группы (теги) чатов.
- `regional_whitelist` — глобальный whitelist доверенных лиц тенанта;
  исключение из антискам-детектора.
- `join_blacklist` — заблокированные за скам; алерт при повторном добавлении.
- `join_spam_incident` — инциденты детектора окна (≥N чатов за T минут).
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "e5f6a7b8c9d0"
down_revision: Union[str, None] = "d4e5f6a7b8c9"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ── chats: гео-привязка (nullable-переопределения) ──────────────────
    op.add_column("chats", sa.Column("geo_city", sa.String(length=128), nullable=True))
    op.add_column("chats", sa.Column("geo_municipality", sa.String(length=128), nullable=True))
    op.add_column("chats", sa.Column("geo_district", sa.String(length=128), nullable=True))
    op.add_column("chats", sa.Column("geo_address", sa.String(length=255), nullable=True))
    op.add_column("chats", sa.Column("geo_uk_name", sa.String(length=255), nullable=True))
    op.create_index("ix_chats_geo_city", "chats", ["tenant_id", "geo_city"])
    op.create_index("ix_chats_geo_municipality", "chats", ["tenant_id", "geo_municipality"])

    # ── chat_group / chat_group_link ─────────────────────────────────────
    op.create_table(
        "chat_group",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "name", name="uq_chat_group_tenant_name"),
    )
    op.create_index("ix_chat_group_tenant", "chat_group", ["tenant_id"])

    op.create_table(
        "chat_group_link",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("chat_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("group_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.ForeignKeyConstraint(["chat_id"], ["chats.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["group_id"], ["chat_group.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("chat_id", "group_id", name="uq_chat_group_link"),
    )
    op.create_index("ix_chat_group_link_group", "chat_group_link", ["group_id"])

    # ── regional_whitelist ───────────────────────────────────────────────
    op.create_table(
        "regional_whitelist",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("external_user_id", sa.BigInteger(), nullable=False),
        sa.Column("full_name", sa.String(length=255), nullable=True),
        sa.Column("phone", sa.String(length=32), nullable=True),
        sa.Column("role_title", sa.String(length=255), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("added_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["added_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "external_user_id", name="uq_regwl_tenant_user"),
    )
    op.create_index("ix_regwl_tenant", "regional_whitelist", ["tenant_id"])

    # ── join_blacklist ───────────────────────────────────────────────────
    op.create_table(
        "join_blacklist",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("external_user_id", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("user_name", sa.String(length=255), nullable=True),
        sa.Column("added_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["added_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "external_user_id", name="uq_joinbl_tenant_user"),
    )
    op.create_index("ix_joinbl_tenant", "join_blacklist", ["tenant_id"])

    # ── join_spam_incident ───────────────────────────────────────────────
    op.create_table(
        "join_spam_incident",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("external_user_id", sa.BigInteger(), nullable=False),
        sa.Column("user_name", sa.String(length=255), nullable=True),
        sa.Column("chat_ids", postgresql.JSONB(), nullable=False, server_default="[]"),
        sa.Column("chats_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("window_minutes", sa.Integer(), nullable=False, server_default="10"),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="open"),
        sa.Column("action_taken", sa.String(length=32), nullable=True),
        sa.Column("resolved_by_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["resolved_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_joinspam_tenant_status", "join_spam_incident", ["tenant_id", "status"])
    op.create_index("ix_joinspam_tenant_user", "join_spam_incident", ["tenant_id", "external_user_id"])


def downgrade() -> None:
    op.drop_index("ix_joinspam_tenant_user", table_name="join_spam_incident")
    op.drop_index("ix_joinspam_tenant_status", table_name="join_spam_incident")
    op.drop_table("join_spam_incident")

    op.drop_index("ix_joinbl_tenant", table_name="join_blacklist")
    op.drop_table("join_blacklist")

    op.drop_index("ix_regwl_tenant", table_name="regional_whitelist")
    op.drop_table("regional_whitelist")

    op.drop_index("ix_chat_group_link_group", table_name="chat_group_link")
    op.drop_table("chat_group_link")
    op.drop_index("ix_chat_group_tenant", table_name="chat_group")
    op.drop_table("chat_group")

    op.drop_index("ix_chats_geo_municipality", table_name="chats")
    op.drop_index("ix_chats_geo_city", table_name="chats")
    op.drop_column("chats", "geo_uk_name")
    op.drop_column("chats", "geo_address")
    op.drop_column("chats", "geo_district")
    op.drop_column("chats", "geo_municipality")
    op.drop_column("chats", "geo_city")
