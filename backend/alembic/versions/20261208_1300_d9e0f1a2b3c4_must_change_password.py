"""must_change_password

Revision ID: d9e0f1a2b3c4
Revises: b2c3d4e5f6a7
Create Date: 2026-12-08 13:00:00.000000+00:00

Флаг обязательной смены пароля: выставляется при создании пользователя
и при admin-reset пароля, сбрасывается в `change-password`. Фронт по флагу
в login/refresh-ответе принудительно показывает экран смены пароля.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "d9e0f1a2b3c4"
down_revision: Union[str, None] = "b2c3d4e5f6a7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "must_change_password",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "must_change_password")
