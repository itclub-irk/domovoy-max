"""Доменные модели для Модуля 1 (Moderation).

Доменная модель модерации, словарей, нарушений и санкций.
PoC `app/moderation.py` (in-memory ProfanityFilter) сосуществует с БД-слоем
и будет переключён на чтение из БД отдельным шагом.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum as SAEnum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


# ─── Enums ────────────────────────────────────────────────────────────────


class PolicyScope(str, enum.Enum):
    tenant = "tenant"
    chat = "chat"


class CounterPeriod(str, enum.Enum):
    lifetime = "lifetime"
    month = "month"
    week = "week"


class PhishingKind(str, enum.Enum):
    exact = "exact"
    domain = "domain"
    regex = "regex"


class WhitelistScope(str, enum.Enum):
    tenant = "tenant"
    chat = "chat"


class ViolationKind(str, enum.Enum):
    profanity = "profanity"
    phishing = "phishing"
    mixed = "mixed"


# ─── ModerationPolicy ─────────────────────────────────────────────────────


class ModerationPolicy(Base):
    __tablename__ = "moderation_policy"
    __table_args__ = (
        UniqueConstraint("scope", "tenant_id", "chat_id", name="uq_modpolicy_scope"),
        Index("ix_modpolicy_tenant", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    scope: Mapped[PolicyScope] = mapped_column(SAEnum(PolicyScope, name="policy_scope"), nullable=False)
    chat_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("chats.id", ondelete="CASCADE"), nullable=True
    )
    period: Mapped[CounterPeriod] = mapped_column(
        SAEnum(CounterPeriod, name="counter_period"), nullable=False, default=CounterPeriod.month
    )
    # Формат mute_scale: номер нарушения → действие и длительность санкции.
    # Пример: {"1": {"action": "warn"}, "2": {"action": "mute", "duration_minutes": 60}, ...}
    mute_scale: Mapped[dict] = mapped_column(JSONB, nullable=False)
    shadow_mode: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


# ─── ProfanityDict ────────────────────────────────────────────────────────


class ProfanityDict(Base):
    __tablename__ = "profanity_dict"
    __table_args__ = (
        UniqueConstraint("tenant_id", "word", name="uq_profanity_tenant_word"),
        Index("ix_profanity_tenant", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    word: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# ─── PhishingPattern ──────────────────────────────────────────────────────


class PhishingPattern(Base):
    __tablename__ = "phishing_pattern"
    __table_args__ = (
        UniqueConstraint("tenant_id", "pattern", "kind", name="uq_phishing_tenant_pattern"),
        Index("ix_phishing_tenant", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    pattern: Mapped[str] = mapped_column(String(512), nullable=False)
    kind: Mapped[PhishingKind] = mapped_column(SAEnum(PhishingKind, name="phishing_kind"), nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# ─── Whitelist ────────────────────────────────────────────────────────────


class Whitelist(Base):
    __tablename__ = "whitelist"
    __table_args__ = (
        UniqueConstraint("tenant_id", "chat_id", "external_user_id", name="uq_whitelist"),
        Index("ix_whitelist_tenant_user", "tenant_id", "external_user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    scope: Mapped[WhitelistScope] = mapped_column(
        SAEnum(WhitelistScope, name="whitelist_scope"), nullable=False
    )
    chat_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("chats.id", ondelete="CASCADE"), nullable=True
    )
    external_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# ─── Violation ────────────────────────────────────────────────────────────


class Violation(Base):
    __tablename__ = "violation"
    __table_args__ = (
        UniqueConstraint("chat_id", "external_message_id", name="uq_violation_chat_msg"),
        Index("ix_violation_chat_user", "chat_id", "external_user_id"),
        Index("ix_violation_ts", "ts"),
        Index("ix_violation_tenant_ts", "tenant_id", "ts"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("chats.id", ondelete="CASCADE"), nullable=False
    )
    external_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    external_message_id: Mapped[str] = mapped_column(String(128), nullable=False)
    # ['слово1', 'слово2'] для profanity, ['<pattern_id>'] для phishing.
    matched: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    kind: Mapped[ViolationKind] = mapped_column(
        SAEnum(ViolationKind, name="violation_kind"), nullable=False
    )
    severity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    whitelisted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # warn | delete | mute_1h | mute_12h | mute_inf | shadow | skipped
    action_taken: Mapped[str | None] = mapped_column(String(32), nullable=True)
    level: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Контекст для разбора кейса на странице «Нарушения»:
    message_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    author_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    author_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# ─── UnblockRequest ───────────────────────────────────────────────────────


class UnblockRequest(Base):
    """Заявка от жильца на разблокировку, поданная через ЛС бота.

    Создаётся когда замьюченный пользователь пишет в личку боту триггерную
    фразу ("разблок", "unmute" и т.п.). Решение принимает tenant_admin или
    operator через UI. При approve вызывается `release_mute_core` (тот же
    путь, что и в /mutes/release).
    """
    __tablename__ = "unblock_request"
    __table_args__ = (
        Index("ix_unblock_tenant_status", "tenant_id", "status"),
        Index("ix_unblock_tenant_user_created", "tenant_id", "external_user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    mute_state_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("mute_state.id", ondelete="CASCADE"), nullable=False
    )
    external_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # external_chat_id личного диалога — куда бот пришлёт результат решения
    external_chat_id_dm: Mapped[int] = mapped_column(BigInteger, nullable=False)
    requester_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    requester_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    message_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    # pending | approved | rejected
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    decided_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# ─── MuteState ────────────────────────────────────────────────────────────


class MuteState(Base):
    __tablename__ = "mute_state"
    __table_args__ = (
        UniqueConstraint("chat_id", "external_user_id", name="uq_mute_chat_user"),
        Index("ix_mute_until", "mute_until"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("chats.id", ondelete="CASCADE"), nullable=False
    )
    external_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    level: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # NULL = мут снят/не применявшийся (level = 0) либо бессрочный (level > 0).
    # Единое правило активности — app/services/mute_semantics.active_mute_clause.
    mute_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lifetime_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    month_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Якорь календарного месяца, к которому относится `month_count`: формат "YYYY-MM".
    month_anchor: Mapped[str | None] = mapped_column(String(7), nullable=True)
    week_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Якорь ISO-недели, к которой относится `week_count`: формат "YYYY-Www"
    # (например "2026-W49"; ISO-год — неделя 1 содержит первый четверг).
    week_anchor: Mapped[str | None] = mapped_column(String(8), nullable=True)
    last_violation_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
