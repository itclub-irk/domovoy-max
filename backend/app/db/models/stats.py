"""Ежедневные снапшоты статистики тенанта (M1 «Аналитика и дашборд»).

Одна строка — значение одной метрики за один день в разрезе `scope`/`dims`.
Raw-события не храним: цифры считаются один раз в сутки сервисом
`app/services/stats_agg.py`, снапшоты бессрочны (ретенция не применяется —
объём одной строки на метрику в день ничтожен, а история нужна для трендов).

`dims_hash` — md5 канонического JSON разреза: уникальный ключ снапшота
не может опираться на JSONB (порядок ключей в JSONB не определён), поэтому
разрез дублируется детерминированным хешем.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


def dims_hash(dims: dict[str, Any] | None) -> str:
    """Канонический md5 разреза: порядок ключей и пробелы не влияют."""
    payload = json.dumps(
        dims or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.md5(payload.encode("utf-8")).hexdigest()


class StatsDaily(Base):
    __tablename__ = "stats_daily"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "date",
            "scope",
            "metric",
            "dims_hash",
            name="uq_stats_daily",
        ),
        Index("ix_stats_daily_tenant_date", "tenant_id", "date"),
        Index("ix_stats_daily_tenant_metric_date", "tenant_id", "metric", "date"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    # День снапшота в UTC (границы — [00:00, 24:00) UTC).
    date: Mapped[date] = mapped_column(Date, nullable=False)
    # Разрез: tenant — по всему тенанту, chat/uk/geo — будущие детализации.
    scope: Mapped[str] = mapped_column(String(16), nullable=False, default="tenant")
    dims: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    dims_hash: Mapped[str] = mapped_column(String(32), nullable=False)
    metric: Mapped[str] = mapped_column(String(64), nullable=False)
    value: Mapped[float] = mapped_column(Numeric(18, 4), nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
