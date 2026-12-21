"""ai_helper_tables

Revision ID: e3f4a5b6c7d8
Revises: d2a39e1b5f47
Create Date: 2026-06-02 13:00:00.000000+00:00

Миграция под Шаг 2 ИИ-помощника:
1. `tenants.description text NULL` — описание УК для системного промпта LLM.
2. Расширение `tenants.settings` дефолтным JSON-блоком `ai`:
   {"ai": {"enabled": false, "model": null}}.
   Делается JSONB-merge'ом, чтобы не перетереть существующие настройки.
3. Таблица `faq_entries` — пары вопрос/ответ, заполняется УК через админку,
   подмешивается в контекст LLM. Soft-delete через `deleted_at`.
4. Таблица `ai_log` — лог запросов к ИИ (для метрик и просмотра последних 20
   в админке). TTL 90 дней реализуется отдельным cleanup-job-ом позже.

Таблицы истории запросов и ответов ИИ-помощника.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID, JSONB, ARRAY


revision: str = "e3f4a5b6c7d8"
down_revision: Union[str, None] = "d2a39e1b5f47"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1) tenants.description
    op.add_column("tenants", sa.Column("description", sa.Text(), nullable=True))

    # 2) Расширение tenants.settings: дописываем default-блок 'ai', не перетирая остальное.
    op.execute(
        """
        UPDATE tenants
        SET settings = COALESCE(settings, '{}'::jsonb)
                       || jsonb_build_object('ai',
                            COALESCE(settings->'ai', '{}'::jsonb)
                            || jsonb_build_object('enabled', false, 'model', NULL)
                          )
        WHERE NOT (settings ? 'ai')
           OR NOT (settings->'ai' ? 'enabled')
           OR NOT (settings->'ai' ? 'model')
        """
    )

    # 3) faq_entries
    op.create_table(
        "faq_entries",
        sa.Column("id", UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", UUID(as_uuid=True), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=False),
        sa.Column("tags", ARRAY(sa.String(length=64)), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("created_by_user_id", UUID(as_uuid=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by_user_id"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_faq_tenant_active", "faq_entries", ["tenant_id", "deleted_at"])

    # 4) ai_log
    op.create_table(
        "ai_log",
        sa.Column("id", UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", UUID(as_uuid=True), nullable=False),
        sa.Column("external_user_id", sa.BigInteger(), nullable=True),
        sa.Column("source", sa.String(length=16), nullable=False),  # 'dm' | 'mention'
        sa.Column("question_text", sa.Text(), nullable=False),
        sa.Column("answer_text", sa.Text(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("model", sa.String(length=128), nullable=False),
        sa.Column("fallback", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_ai_log_tenant_ts", "ai_log", ["tenant_id", "ts"])


def downgrade() -> None:
    op.drop_index("ix_ai_log_tenant_ts", table_name="ai_log")
    op.drop_table("ai_log")
    op.drop_index("ix_faq_tenant_active", table_name="faq_entries")
    op.drop_table("faq_entries")
    # Откатываем только подблок 'ai' из settings, не трогая остальное.
    op.execute("UPDATE tenants SET settings = settings - 'ai' WHERE settings ? 'ai'")
    op.drop_column("tenants", "description")
