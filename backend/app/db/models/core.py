"""Ядро доменной модели: тенанты, пользователи, боты, чаты и audit log.

Используются UUIDv4, роли пользователей, 2FA-поля и связи с моделями
Moderation/Emergency/Broadcast из отдельных модулей.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum as SAEnum,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

if TYPE_CHECKING:
    pass


# ─── Enums ────────────────────────────────────────────────────────────────


class BotStatus(str, enum.Enum):
    active = "active"
    paused = "paused"
    disabled = "disabled"


class BotType(str, enum.Enum):
    moderation = "moderation"
    emergency = "emergency"
    broadcast = "broadcast"
    multipurpose = "multipurpose"  # пилотный режим: один бот = все функции


class Messenger(str, enum.Enum):
    max = "max"


class UserRole(str, enum.Enum):
    superadmin = "superadmin"
    tenant_admin = "tenant_admin"
    operator = "operator"
    viewer = "viewer"


# ─── Tenants ──────────────────────────────────────────────────────────────


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Europe/Moscow")
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Кастомизируемое приветствие бота в групповых чатах (intro-блок). NULL = дефолт.
    # Плейсхолдеры: {tenant_name}, {bot_handle}.
    welcome_intro: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Кастомизируемый текст ответа на команду «помощь». NULL = дефолт.
    # Плейсхолдеры: {tenant_name}, {bot_handle}.
    help_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    settings: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    users: Mapped[list[User]] = relationship(back_populates="tenant", cascade="all, delete-orphan")
    bots: Mapped[list[Bot]] = relationship(back_populates="tenant", cascade="all, delete-orphan")


# ─── Admin users (учётки админки, не путать с external_user_id) ──────────


class User(Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("tenant_id", "email", name="uq_users_tenant_email"),)

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    role: Mapped[UserRole] = mapped_column(SAEnum(UserRole, name="user_role"), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    totp_secret: Mapped[str | None] = mapped_column(String(64), nullable=True)
    totp_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    must_change_password: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    tenant: Mapped[Tenant] = relationship(back_populates="users")


# ─── Bots ─────────────────────────────────────────────────────────────────


class Bot(Base):
    __tablename__ = "bots"
    __table_args__ = (
        UniqueConstraint("messenger", "bot_external_id", name="uq_bots_messenger_extid"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    messenger: Mapped[Messenger] = mapped_column(SAEnum(Messenger, name="messenger"), nullable=False, default=Messenger.max)
    type: Mapped[BotType] = mapped_column(SAEnum(BotType, name="bot_type"), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    bot_external_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Пер-ботовая «личность» — переопределения на уровне бота. NULL = наследовать
    # от тенанта (и дальше — дефолт). Нужно, чтобы два юрлица в одном кабинете
    # представлялись каждый своим именем/приветствием и отвечали из своего FAQ.
    # display_name — имя УК, которое видит житель (в приветствии, помощи, ИИ);
    # description — самоописание для ИИ-промпта; welcome_intro/help_text —
    # кастомные шаблоны (плейсхолдеры {tenant_name}, {bot_handle}).
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    welcome_intro: Mapped[str | None] = mapped_column(Text, nullable=True)
    help_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Токен шифруется в приложении (Fernet) — храним base64 строку.
    token_encrypted: Mapped[str] = mapped_column(Text, nullable=False)
    webhook_secret: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[BotStatus] = mapped_column(SAEnum(BotStatus, name="bot_status"), nullable=False, default=BotStatus.active)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    tenant: Mapped[Tenant] = relationship(back_populates="bots")
    chats: Mapped[list[Chat]] = relationship(back_populates="bot", cascade="all, delete-orphan")


# ─── Chats ────────────────────────────────────────────────────────────────


class Chat(Base):
    __tablename__ = "chats"
    __table_args__ = (
        UniqueConstraint("bot_id", "external_chat_id", name="uq_chats_bot_extid"),
        Index("ix_chats_tenant_id", "tenant_id"),
        Index("ix_chats_tenant_status", "tenant_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    bot_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bots.id", ondelete="CASCADE"), nullable=False
    )
    # chat_id в MAX — int (для групп отрицательный), храним как BigInteger.
    external_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # dialog | chat | channel
    chat_type: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Процедура одобрения: pending → active (после approve) / disabled
    # Личные диалоги (chat_type='dialog') создаются сразу со status='active'.
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    approved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    joined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Права бота в чате МАКС (None = ещё не проверяли). Обновляется при
    # bot_added, при команде «проверь», и по запросу через UI.
    bot_has_admin_rights: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    bot_rights_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Гео-привязка чата (трек «Служба ЖКХ ИО») — заполняется импортом реестра
    # заказчика или ручной разметкой в UI. NULL = не размечено.
    geo_city: Mapped[str | None] = mapped_column(String(128), nullable=True)
    geo_municipality: Mapped[str | None] = mapped_column(String(128), nullable=True)
    geo_district: Mapped[str | None] = mapped_column(String(128), nullable=True)
    geo_address: Mapped[str | None] = mapped_column(String(255), nullable=True)
    geo_uk_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    settings: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    bot: Mapped[Bot] = relationship(back_populates="chats")


# ─── Audit Log ────────────────────────────────────────────────────────────


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (
        Index("ix_audit_log_tenant_ts", "tenant_id", "ts"),
        Index("ix_audit_log_action_ts", "action", "ts"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="SET NULL"), nullable=True
    )
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[str] = mapped_column(String(128), nullable=False)
    target_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict)
    ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
