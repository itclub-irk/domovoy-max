"""chat_status_approval

Revision ID: c8b4f72a1e93
Revises: a1f3c92e7b14
Create Date: 2026-06-01 14:30:00.000000+00:00

Добавляет в `chats` три поля для процедуры одобрения чата администратором УК:
- `status`: pending | active | disabled
- `approved_by_user_id`, `approved_at`: кто и когда одобрил

После миграции:
- Все диалоги (`chat_type='dialog'`) автоматически получают `status='active'`
  (личные диалоги не требуют согласования УК).
- Все групповые чаты остаются в `status='pending'` (default).
- Существующий пилотный чат активируется отдельным UPDATE из приложения
  (после миграции), чтобы не зашивать конкретный `external_chat_id` в код миграции.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID


revision: str = "c8b4f72a1e93"
down_revision: Union[str, None] = "a1f3c92e7b14"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "chats",
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
    )
    op.add_column(
        "chats",
        sa.Column("approved_by_user_id", UUID(as_uuid=True), nullable=True),
    )
    op.add_column(
        "chats",
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_foreign_key(
        "chats_approved_by_user_id_fkey",
        source_table="chats",
        referent_table="users",
        local_cols=["approved_by_user_id"],
        remote_cols=["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_chats_tenant_status", "chats", ["tenant_id", "status"])

    # Личные диалоги активируем автоматически — они не требуют согласования УК
    op.execute("UPDATE chats SET status='active' WHERE chat_type='dialog'")


def downgrade() -> None:
    op.drop_index("ix_chats_tenant_status", table_name="chats")
    op.drop_constraint("chats_approved_by_user_id_fkey", "chats", type_="foreignkey")
    op.drop_column("chats", "approved_at")
    op.drop_column("chats", "approved_by_user_id")
    op.drop_column("chats", "status")
