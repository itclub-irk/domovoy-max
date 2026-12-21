"""violation_context_fields

Revision ID: a1f3c92e7b14
Revises: db4e7470dfdb
Create Date: 2026-05-30 09:30:00.000000+00:00

Добавляет в таблицу violation три поля, чтобы на странице «Нарушения»
было видно повод бана и кто именно нарушил:
- message_text   — исходный текст сообщения (всё, что бот успел увидеть до удаления)
- author_name    — first_name + last_name автора (как пришло в webhook)
- author_username — @username, если задан (в MAX может быть None)

Поля nullable: старые записи без этих данных остаются, новые — заполняются.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a1f3c92e7b14"
down_revision: Union[str, None] = "db4e7470dfdb"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("violation", sa.Column("message_text", sa.Text(), nullable=True))
    op.add_column("violation", sa.Column("author_name", sa.String(length=255), nullable=True))
    op.add_column("violation", sa.Column("author_username", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("violation", "author_username")
    op.drop_column("violation", "author_name")
    op.drop_column("violation", "message_text")