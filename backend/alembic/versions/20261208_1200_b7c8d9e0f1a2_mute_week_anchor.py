"""mute_week_anchor

Revision ID: b7c8d9e0f1a2
Revises: a1b2c3d4e5f6
Create Date: 2026-12-08 12:00:00.000000+00:00

Период «неделя» в счётчиках санкций не работал: `MuteState.week_count`
только инкрементировался, якоря сброса не было — при `period=week` шкала
фактически становилась пожизненной. По образцу `month_anchor` добавляем
`week_anchor` — ISO-неделю счётчика в формате "YYYY-Www" ("2026-W49").

Колонка nullable: у действующих строк якоря нет, при следующем нарушении
он выставится, а `week_count` начнёт считаться с новой недели (окно
совместимости — 0).
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b7c8d9e0f1a2"
down_revision: Union[str, None] = "a2b3c4d5e6f7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("mute_state", sa.Column("week_anchor", sa.String(length=8), nullable=True))


def downgrade() -> None:
    op.drop_column("mute_state", "week_anchor")
