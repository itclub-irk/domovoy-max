"""joinspam_open_unique

Revision ID: a2b3c4d5e6f7
Revises: a1b2c3d4e5f6
Create Date: 2026-12-08 12:00:00.000000+00:00

Дедуп open-инцидентов антискам-детектора на уровне БД.

Два одновременных события `user_added` по одному субъекту (разные поллеры
тенанта) проходили вставку параллельно: проверка «open-инцидент уже есть»
у обоих возвращала None → два открытых инцидента на одного субъекта.
Частичный уникальный индекс `(tenant_id, external_user_id, subject_kind)
WHERE status='open'` закрывает гонку; код ловит IntegrityError и обновляет
инцидент победителя.

Перед созданием индекса чистим уже накопившиеся дубли: у каждой группы
(tenant_id, external_user_id, subject_kind) оставляем самый свежий open,
остальные закрываем. Колонки `note` у `join_spam_incident` нет, поэтому
признак автозакрытия пишем в `action_taken='deduplicated'`
(в UI такие инциденты видны в «Решённых»).
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a2b3c4d5e6f7"
down_revision: Union[str, None] = "a1b2c3d4e5f6"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Дубли open-инцидентов: оставляем самый свежий (created_at, id), остальные
    # закрываем как resolved/deduplicated.
    op.execute(
        """
        WITH ranked AS (
            SELECT id,
                   row_number() OVER (
                       PARTITION BY tenant_id, external_user_id, subject_kind
                       ORDER BY created_at DESC, id DESC
                   ) AS rn
            FROM join_spam_incident
            WHERE status = 'open'
        )
        UPDATE join_spam_incident AS i
        SET status = 'resolved',
            action_taken = 'deduplicated',
            resolved_at = now()
        FROM ranked AS r
        WHERE i.id = r.id AND r.rn > 1
        """
    )
    op.create_index(
        "uq_joinspam_open_subject",
        "join_spam_incident",
        ["tenant_id", "external_user_id", "subject_kind"],
        unique=True,
        postgresql_where=sa.text("status = 'open'"),
    )


def downgrade() -> None:
    op.drop_index("uq_joinspam_open_subject", table_name="join_spam_incident")
