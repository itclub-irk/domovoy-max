"""Гео-реестр, группы чатов, региональный whitelist и антискам-детектор.

- `ChatGroup` / `ChatGroupLink` — произвольные группы (теги) чатов для
  таргетинга рассылок. Many-to-many без доп. полей.
- `RegionalWhitelist` — глобальный (на тенант) список доверенных лиц
  (председатели советов домов, депутаты, сотрудники). Исключаются из
  антискам-детектора; управляется сотрудниками Службы самостоятельно (Operator+).
- `JoinBlacklist` — заблокированные за скам: при повторном добавлении в любой
  чат тенанта — алерт (авто-удаление — опция, дефолт off).
- `JoinSpamIncident` — инцидент антискам-детектора: пользователь добавлен в
  ≥N чатов за окно T минут. Дефолтное действие — алерт с ручным решением.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


# ─── ChatGroup ────────────────────────────────────────────────────────────


class ChatGroup(Base):
    """Группа (тег) чатов для таргетинга рассылок: «выштаг», «дома ЖИЛКОМа»."""

    __tablename__ = "chat_group"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_chat_group_tenant_name"),
        Index("ix_chat_group_tenant", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ChatGroupLink(Base):
    """Связь чат ↔ группа (many-to-many)."""

    __tablename__ = "chat_group_link"
    __table_args__ = (
        UniqueConstraint("chat_id", "group_id", name="uq_chat_group_link"),
        Index("ix_chat_group_link_group", "group_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    chat_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("chats.id", ondelete="CASCADE"), nullable=False
    )
    group_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("chat_group.id", ondelete="CASCADE"), nullable=False
    )


# ─── RegionalWhitelist ────────────────────────────────────────────────────


class RegionalWhitelist(Base):
    """Глобальный региональный whitelist доверенных лиц тенанта.

    Пользователь из этого списка исключается из антискам-детектора
    (законные массовые добавления — например, председатель совета дома,
    которого добавляют в десятки чатов подряд).
    """

    __tablename__ = "regional_whitelist"
    __table_args__ = (
        UniqueConstraint("tenant_id", "external_user_id", name="uq_regwl_tenant_user"),
        Index("ix_regwl_tenant", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    external_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    full_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Роль/должность: «председатель совета дома», «депутат», «сотрудник Службы».
    role_title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    added_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# ─── JoinBlacklist ────────────────────────────────────────────────────────


class JoinBlacklist(Base):
    """Заблокированные за массовые добавления (скам).

    При добавлении такого пользователя в любой чат тенанта создаётся алерт
    (audit `joinspam.blacklist_join`). Авто-удаление — опция
    `tenants.settings.joinspam_auto_kick` (дефолт off).
    """

    __tablename__ = "join_blacklist"
    __table_args__ = (
        UniqueConstraint("tenant_id", "external_user_id", name="uq_joinbl_tenant_user"),
        Index("ix_joinbl_tenant", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    external_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    user_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    added_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# ─── JoinSpamIncident ─────────────────────────────────────────────────────


class JoinSpamIncident(Base):
    """Инцидент антискам-детектора: один пользователь добавлен в ≥N чатов
    за окно T минут (пороги — `tenants.settings.joinspam_*`).

    Дефолтное действие — алерт с ручным решением оператора (status=open →
    resolved/dismissed). `chat_ids` — снимок чатов окна для кнопки
    «удалить из чатов».
    """

    __tablename__ = "join_spam_incident"
    __table_args__ = (
        Index("ix_joinspam_tenant_status", "tenant_id", "status"),
        Index("ix_joinspam_tenant_user", "tenant_id", "external_user_id"),
        # Один open-инцидент на субъекта одного вида: гонку поллеров ловит БД,
        # код обрабатывает IntegrityError → обновление существующего инцидента.
        Index(
            "uq_joinspam_open_subject",
            "tenant_id", "external_user_id", "subject_kind",
            unique=True,
            postgresql_where=text("status = 'open'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    external_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    user_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Субъект детекции: added_user — сам добавляемый пользователь (классика
    # «один и тот же человек во много чатов»); inviter — приглашающий
    # (скамер массово добавляет жертв/ботов; счётчик идёт по inviter_id
    # события user_added).
    subject_kind: Mapped[str] = mapped_column(String(20), nullable=False, default="added_user")
    # Кто добавлял (inviter_id события user_added), если известно. None —
    # вступление по invite-link или MAX не передал пригласившего.
    inviter_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # Снимок: [{external_chat_id, title}] — чаты, куда добавляли за окно.
    chat_ids: Mapped[list] = mapped_column(JSONB, nullable=False, default=list)
    chats_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    window_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=10)
    # open | resolved | dismissed
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    # kicked | blacklisted | dismissed
    action_taken: Mapped[str | None] = mapped_column(String(32), nullable=True)
    resolved_by_user_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# ─── UkRepresentative ─────────────────────────────────────────────────────


class UkRepresentative(Base):
    """Представитель УК — сотрудник управляющей компании, которого бот
    автоматически добавляет (и назначает админом) во все чаты его УК.

    Реестр ведёт оператор (импорт CSV или вручную), синхронизация —
    фоновая задача `/region/uk-representatives/sync`. Привязка чатов к УК —
    через `Chat.geo_uk_name` (импорт реестра заказчика).

    is_active=False — представитель убыл (уволен/заменён): синхронизация
    с флагом remove_deactivated вычищает его из чатов УК.
    """

    __tablename__ = "uk_representative"
    __table_args__ = (
        UniqueConstraint("tenant_id", "uk_name", "external_user_id", name="uq_ukrep_tenant_uk_user"),
        Index("ix_ukrep_tenant_uk", "tenant_id", "uk_name"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    # Точное совпадение с Chat.geo_uk_name (реестр заказчика).
    uk_name: Mapped[str] = mapped_column(String(255), nullable=False)
    external_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    full_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Назначать админом чатов УК при синхронизации с полным набором прав.
    make_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    added_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


# ─── JoinRequest ──────────────────────────────────────────────────────────


class JoinRequest(Base):
    """Заявка жителя на вступление в чат дома, поданная в личке бота.

    Житель пишет боту в ЛС → диалог (ФИО → основание → адрес) → заявка
    оператору Службы. Оператор в UI одобряет (бот добавляет пользователя
    в выбранный чат через AddMembersChat) или отклоняет. Решение приходит
    пользователю в ЛС.

    `matched_chat_id` — чат, подобранный автоматически по адресу (подсказка
    оператору; он может выбрать другой).
    """

    __tablename__ = "join_request"
    __table_args__ = (
        Index("ix_joinreq_tenant_status", "tenant_id", "status"),
        Index("ix_joinreq_tenant_user", "tenant_id", "external_user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    # Бот, через чью личку подана заявка — ему и отвечаем о решении.
    bot_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bots.id", ondelete="CASCADE"), nullable=False
    )
    external_user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    external_chat_id_dm: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Имя аккаунта MAX на момент подачи (для карточки оператора).
    account_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    # Основание: «собственник кв. 5», «наниматель по договору соцнайма»…
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    address: Mapped[str] = mapped_column(String(255), nullable=False)
    matched_chat_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("chats.id", ondelete="SET NULL"), nullable=True
    )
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
