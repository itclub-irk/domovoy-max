"""bot_personality

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-07-16 14:00:00.000000+00:00

Пер-ботовая «личность» — чтобы два юрлица могли жить в одном кабинете и каждый
бот представлялся своим юрлицом и отвечал из своей базы знаний.

До сих пор по ботам разделялись только Chat, Broadcast и EmergencyContact.
А всё, что житель видит от бота как «кто это и чьими знаниями отвечает»
(приветствие, ответ на «помощь», имя УК в ИИ-промпте, FAQ), бралось из тенанта.
Два бота в одном кабинете представились бы одним юрлицом и отвечали из общего FAQ.

Семантика: все новые поля — переопределения на уровне бота.
- `bots.display_name/description/welcome_intro/help_text = NULL` — наследуем от
  тенанта (и дальше — дефолт). Заполнено — этот бот использует своё.
- `faq_entries.bot_id IS NULL` — запись общая для кабинета; `= <id>` — своя у бота.
  ИИ бота видит объединение: общие записи кабинета + свои. (Дубля кода, как у
  контактов, тут нет — FAQ это независимые Q&A, объединяются, а не вытесняются.)

Все существующие боты/FAQ получают NULL => поведение не меняется до заполнения.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "d4e5f6a7b8c9"
down_revision: Union[str, None] = "c3d4e5f6a7b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ── bots: поля личности (nullable-переопределения) ──────────────────
    op.add_column("bots", sa.Column("display_name", sa.String(length=255), nullable=True))
    op.add_column("bots", sa.Column("description", sa.Text(), nullable=True))
    op.add_column("bots", sa.Column("welcome_intro", sa.Text(), nullable=True))
    op.add_column("bots", sa.Column("help_text", sa.Text(), nullable=True))

    # ── faq_entries: привязка к боту ────────────────────────────────────
    op.add_column(
        "faq_entries",
        sa.Column("bot_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_faq_bot", "faq_entries", "bots",
        ["bot_id"], ["id"], ondelete="CASCADE",
    )
    # Отбор в ИИ-контекст: WHERE tenant_id=? AND deleted_at IS NULL
    #                      AND (bot_id IS NULL OR bot_id=?)
    op.create_index("ix_faq_tenant_bot", "faq_entries", ["tenant_id", "bot_id", "deleted_at"])


def downgrade() -> None:
    op.drop_index("ix_faq_tenant_bot", table_name="faq_entries")
    op.drop_constraint("fk_faq_bot", "faq_entries", type_="foreignkey")
    op.drop_column("faq_entries", "bot_id")

    op.drop_column("bots", "help_text")
    op.drop_column("bots", "welcome_intro")
    op.drop_column("bots", "description")
    op.drop_column("bots", "display_name")
