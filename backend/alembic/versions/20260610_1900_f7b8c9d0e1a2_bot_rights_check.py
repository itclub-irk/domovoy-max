"""bot_rights_check

Revision ID: f7b8c9d0e1a2
Revises: e3f4a5b6c7d8
Create Date: 2026-06-10 19:00:00.000000+00:00

Добавляет в `chats` два поля для проверки прав бота в чате МАКС:
- `bot_has_admin_rights bool null` — последний известный статус (None = не проверяли)
- `bot_rights_checked_at timestamp null` — когда был последний get_me_from_chat

Поля заполняются:
- Автоматически при bot_added (после welcome) и при ответе на команду «проверь»
- По запросу через `POST /api/v1/chats/{id}/check-bot-rights`

Используется в:
- UI /chats — значок «права бота» (✓ admin / ⚠ нет прав / ? не проверено)
- /dashboard — алерт «N активных чатов без прав модератора у бота»
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f7b8c9d0e1a2"
down_revision: Union[str, None] = "e3f4a5b6c7d8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "chats",
        sa.Column("bot_has_admin_rights", sa.Boolean(), nullable=True),
    )
    op.add_column(
        "chats",
        sa.Column("bot_rights_checked_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("chats", "bot_rights_checked_at")
    op.drop_column("chats", "bot_has_admin_rights")
