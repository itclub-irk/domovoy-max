"""tenant_welcome_intro

Revision ID: a8b9c0d1e2f3
Revises: f7b8c9d0e1a2
Create Date: 2026-06-10 20:00:00.000000+00:00

Добавляет в `tenants` поле `welcome_intro` — кастомизируемый текст приветствия
бота в групповом чате. Если NULL — используется дефолтный шаблон
«👋 Здравствуйте! Я бот «Домовой Макс» от УК {tenant_name}.».

Доступные плейсхолдеры в шаблоне:
- {tenant_name} — название УК (из `tenants.name`)
- {bot_handle} — @username бота

Остальные части приветствия (правила санкций, инструкция про права бота,
команды) — системные, не редактируются: чтобы изменения в политике модерации
автоматически отражались в тексте, и чтобы УК не сломали критичные подсказки.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a8b9c0d1e2f3"
down_revision: Union[str, None] = "f7b8c9d0e1a2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column("welcome_intro", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("tenants", "welcome_intro")
