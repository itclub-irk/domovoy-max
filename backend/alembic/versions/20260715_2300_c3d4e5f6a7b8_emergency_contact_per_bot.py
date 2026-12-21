"""emergency_contact_per_bot

Revision ID: c3d4e5f6a7b8
Revises: b1c2d3e4f5a6
Create Date: 2026-07-15 23:00:00.000000+00:00

Добавляет в `emergency_contact` поле `bot_id` (nullable) — контакт может быть
общим для кабинета или своим для конкретного бота.

Зачем: у УК бывает несколько юрлиц в одном кабинете, у каждого — свой список
домов и СВОЯ аварийная служба. Контакты резолвились только по `tenant_id`, т.е.
телефон АДС в кабинете был один на всех, и житель дома юрлица №2 получил бы АДС
юрлица №1 — неверный номер в аварийной ситуации.

Семантика:
- `bot_id IS NULL`  — контакт общий для всех ботов кабинета (101/102/112, ЕДДС);
- `bot_id = <id>`   — переопределение для этого бота (АДС конкретного юрлица),
  выигрывает у общей записи с тем же `code`.

Существующие записи получают NULL => остаются общими => поведение не меняется.

Уникальность: constraint (tenant_id, code) заменён двумя ЧАСТИЧНЫМИ индексами.
Так нужно потому, что в Postgres NULL-ы в UNIQUE считаются различными, и один
индекс (tenant_id, code, bot_id) не помешал бы завести две общие записи с
одинаковым code.
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "c3d4e5f6a7b8"
down_revision: Union[str, None] = "b1c2d3e4f5a6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "emergency_contact",
        sa.Column("bot_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_emcontact_bot", "emergency_contact", "bots",
        ["bot_id"], ["id"], ondelete="CASCADE",
    )
    op.drop_constraint("uq_emcontact_tenant_code", "emergency_contact", type_="unique")
    op.create_index(
        "uq_emcontact_tenant_code_shared", "emergency_contact",
        ["tenant_id", "code"], unique=True,
        postgresql_where=sa.text("bot_id IS NULL"),
    )
    op.create_index(
        "uq_emcontact_tenant_code_bot", "emergency_contact",
        ["tenant_id", "code", "bot_id"], unique=True,
        postgresql_where=sa.text("bot_id IS NOT NULL"),
    )
    op.create_index("ix_emcontact_bot", "emergency_contact", ["bot_id"])


def downgrade() -> None:
    # Пер-ботовые записи снести обязательно: иначе (tenant_id, code) не встанет
    # обратно там, где для одного code есть общая запись и переопределения.
    op.execute("DELETE FROM emergency_contact WHERE bot_id IS NOT NULL")
    op.drop_index("ix_emcontact_bot", table_name="emergency_contact")
    op.drop_index("uq_emcontact_tenant_code_bot", table_name="emergency_contact")
    op.drop_index("uq_emcontact_tenant_code_shared", table_name="emergency_contact")
    op.drop_constraint("fk_emcontact_bot", "emergency_contact", type_="foreignkey")
    op.drop_column("emergency_contact", "bot_id")
    op.create_unique_constraint(
        "uq_emcontact_tenant_code", "emergency_contact", ["tenant_id", "code"]
    )
