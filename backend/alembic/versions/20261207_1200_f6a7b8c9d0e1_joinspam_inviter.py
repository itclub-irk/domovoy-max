"""joinspam_inviter

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-12-07 12:00:00.000000+00:00

Антискам-детектор учитывает `inviter_id` события user_added (кто добавлял).

- `join_spam_incident.subject_kind` (String(20), default 'added_user') —
  субъект детекции: добавляемый пользователь или приглашающий (скамер).
- `join_spam_incident.inviter_id` (BigInteger, nullable) — кто добавлял,
  если MAX передал; None — вступление по invite-link.

Обе колонки совместимы с существующими данными (server_default/NULL).
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f6a7b8c9d0e1"
down_revision: Union[str, None] = "e5f6a7b8c9d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "join_spam_incident",
        sa.Column(
            "subject_kind",
            sa.String(length=20),
            nullable=False,
            server_default="added_user",
        ),
    )
    op.add_column(
        "join_spam_incident",
        sa.Column("inviter_id", sa.BigInteger(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("join_spam_incident", "inviter_id")
    op.drop_column("join_spam_incident", "subject_kind")
