"""tenant_help_text

Revision ID: b1c2d3e4f5a6
Revises: a8b9c0d1e2f3
Create Date: 2026-06-23 17:00:00.000000+00:00

Добавляет в `tenants` поле `help_text` — кастомизируемый текст ответа бота на
команду «помощь» в чате. Если NULL — используется дефолтный шаблон,
согласованный с приветствием (`welcome_intro`).

Доступные плейсхолдеры в шаблоне:
- {tenant_name} — название УК (из `tenants.name`)
- {bot_handle} — @username бота

Парный к `welcome_intro`: раньше помощь была захардкожена, из-за чего после
правки приветствия тексты приветствия и помощи у УК расходились. Теперь оба
редактируются из админки (страница /settings).
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b1c2d3e4f5a6"
down_revision: Union[str, None] = "a8b9c0d1e2f3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column("help_text", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("tenants", "help_text")
