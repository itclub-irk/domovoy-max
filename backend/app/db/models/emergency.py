"""Доменные модели для Модуля 2 (Emergency).

Доменная модель контактов, тем и триггеров экстренных служб.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime, time

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum as SAEnum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    Time,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


# ─── Enums ────────────────────────────────────────────────────────────────


class MatchMode(str, enum.Enum):
    substring = "substring"
    lemma = "lemma"
    fuzzy = "fuzzy"


class ServiceType(str, enum.Enum):
    utility = "utility"           # АДС, газ, тепло — коммунальные службы
    police = "police"
    gas = "gas"
    ambulance = "ambulance"
    fire = "fire"
    edds = "edds"                 # ЕДДС муниципалитета
    emergency_united = "emergency_united"  # 112
    other = "other"


# ─── EmergencyContact ─────────────────────────────────────────────────────


class EmergencyContact(Base):
    """Контакт экстренной службы.

    `bot_id IS NULL` — общий для всех ботов кабинета (101/102/112, ЕДДС).
    `bot_id = <id>` — переопределение для конкретного бота; выигрывает у общей
    записи с тем же `code`. Нужно, когда в одном кабинете несколько юрлиц УК со
    своими АДС: иначе житель дома одного юрлица получит аварийку другого.

    Уникальность держится двумя ЧАСТИЧНЫМИ индексами (миграция c3d4e5f6a7b8):
    NULL-ы в UNIQUE считаются различными, поэтому один индекс по
    (tenant_id, code, bot_id) не помешал бы двум общим записям с одним code.
    """

    __tablename__ = "emergency_contact"
    __table_args__ = (
        Index(
            "uq_emcontact_tenant_code_shared", "tenant_id", "code",
            unique=True, postgresql_where=text("bot_id IS NULL"),
        ),
        Index(
            "uq_emcontact_tenant_code_bot", "tenant_id", "code", "bot_id",
            unique=True, postgresql_where=text("bot_id IS NOT NULL"),
        ),
        Index("ix_emcontact_tenant", "tenant_id"),
        Index("ix_emcontact_bot", "bot_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    bot_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bots.id", ondelete="CASCADE"), nullable=True
    )
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    phone: Mapped[str] = mapped_column(String(64), nullable=False)
    service_type: Mapped[ServiceType] = mapped_column(
        SAEnum(ServiceType, name="emergency_service_type"), nullable=False, default=ServiceType.other
    )
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# ─── Topic ────────────────────────────────────────────────────────────────


class Topic(Base):
    __tablename__ = "emergency_topic"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_emtopic_tenant_name"),
        Index("ix_emtopic_tenant", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    response_template: Mapped[str] = mapped_column(Text, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    cooldown_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=600)
    time_window_start: Mapped[time | None] = mapped_column(Time, nullable=True)
    time_window_end: Mapped[time | None] = mapped_column(Time, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    triggers: Mapped[list[Trigger]] = relationship(
        back_populates="topic", cascade="all, delete-orphan"
    )


# ─── Trigger ──────────────────────────────────────────────────────────────


class Trigger(Base):
    __tablename__ = "emergency_trigger"
    __table_args__ = (
        UniqueConstraint("topic_id", "phrase", name="uq_emtrigger_topic_phrase"),
        Index("ix_emtrigger_topic", "topic_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    topic_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("emergency_topic.id", ondelete="CASCADE"), nullable=False
    )
    phrase: Mapped[str] = mapped_column(String(255), nullable=False)
    match_mode: Mapped[MatchMode] = mapped_column(
        SAEnum(MatchMode, name="emergency_match_mode"), nullable=False, default=MatchMode.substring
    )
    min_similarity: Mapped[float | None] = mapped_column(Float, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    topic: Mapped[Topic] = relationship(back_populates="triggers")


# ─── TriggerLog ───────────────────────────────────────────────────────────


class TriggerLog(Base):
    __tablename__ = "emergency_trigger_log"
    __table_args__ = (
        UniqueConstraint(
            "chat_id", "source_message_id", "topic_id",
            name="uq_emtriggerlog_chat_msg_topic",
        ),
        Index("ix_emtriggerlog_chat_ts", "chat_id", "ts"),
        Index("ix_emtriggerlog_tenant_ts", "tenant_id", "ts"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("chats.id", ondelete="CASCADE"), nullable=False
    )
    topic_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("emergency_topic.id", ondelete="CASCADE"), nullable=False
    )
    external_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_message_id: Mapped[str] = mapped_column(String(128), nullable=False)
    matched_phrase: Mapped[str] = mapped_column(String(255), nullable=False)
    bot_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # responded | skipped_cooldown | skipped_window | skipped_inactive | send_failed
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    skipped_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
