"""Доменные модели для Модуля 3 (Broadcast).

Доменная модель рассылок, вложений и доставок.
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
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


# ─── Enums ────────────────────────────────────────────────────────────────


class BroadcastKind(str, enum.Enum):
    single_chat = "single_chat"
    multi_chat = "multi_chat"
    all_chats = "all_chats"


class BroadcastStatus(str, enum.Enum):
    draft = "draft"
    queued = "queued"
    sending = "sending"
    sent = "sent"
    partially_failed = "partially_failed"
    failed = "failed"
    cancelled = "cancelled"
    edited = "edited"
    deleted = "deleted"


class BroadcastFormat(str, enum.Enum):
    markdown = "markdown"
    plain = "plain"


class AttachmentType(str, enum.Enum):
    photo = "photo"
    video = "video"
    document = "document"
    audio = "audio"


class DeliveryStatus(str, enum.Enum):
    pending = "pending"
    sent = "sent"
    failed = "failed"
    edited = "edited"
    deleted = "deleted"


# ─── Broadcast ────────────────────────────────────────────────────────────


class Broadcast(Base):
    __tablename__ = "broadcast"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_broadcast_idem"),
        Index("ix_broadcast_tenant_status", "tenant_id", "status"),
        Index("ix_broadcast_scheduled", "scheduled_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    author_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    bot_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("bots.id", ondelete="CASCADE"), nullable=False
    )
    # Fan-out по ботам: родитель — логическая рассылка без доставок, дети —
    # реальные рассылки по чатам своего бота. У обычной рассылки NULL.
    # Родитель никогда не исполняется планировщиком (см. broadcast_fanout).
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("broadcast.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    kind: Mapped[BroadcastKind] = mapped_column(
        SAEnum(BroadcastKind, name="broadcast_kind"), nullable=False
    )
    # Снэпшот целевых chat_id (наши UUID, не external). Для `all_chats` заполняется
    # на момент `send_broadcast`.
    target_chat_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(PG_UUID(as_uuid=True)), nullable=False, default=list
    )
    status: Mapped[BroadcastStatus] = mapped_column(
        SAEnum(BroadcastStatus, name="broadcast_status"),
        nullable=False, default=BroadcastStatus.draft,
    )
    text: Mapped[str] = mapped_column(Text, nullable=False)
    format: Mapped[BroadcastFormat] = mapped_column(
        SAEnum(BroadcastFormat, name="broadcast_format"),
        nullable=False, default=BroadcastFormat.markdown,
    )
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    idempotency_key: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    attachments: Mapped[list[BroadcastAttachment]] = relationship(
        back_populates="broadcast", cascade="all, delete-orphan"
    )
    deliveries: Mapped[list[BroadcastDelivery]] = relationship(
        back_populates="broadcast", cascade="all, delete-orphan"
    )
    children: Mapped[list[Broadcast]] = relationship(
        back_populates="parent", cascade="all, delete-orphan", passive_deletes=True
    )
    parent: Mapped[Broadcast | None] = relationship(
        back_populates="children", remote_side=[id]
    )


# ─── BroadcastAttachment ──────────────────────────────────────────────────


class BroadcastAttachment(Base):
    __tablename__ = "broadcast_attachment"
    __table_args__ = (
        Index("ix_broadcast_attachment_broadcast", "broadcast_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    broadcast_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("broadcast.id", ondelete="CASCADE"), nullable=False
    )
    type: Mapped[AttachmentType] = mapped_column(
        SAEnum(AttachmentType, name="attachment_type"), nullable=False
    )
    external_file_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    local_uri: Mapped[str | None] = mapped_column(String(512), nullable=True)
    mime: Mapped[str | None] = mapped_column(String(128), nullable=True)
    size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    original_filename: Mapped[str | None] = mapped_column(String(255), nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    broadcast: Mapped[Broadcast] = relationship(back_populates="attachments")


# ─── BroadcastDelivery ────────────────────────────────────────────────────


class BroadcastDelivery(Base):
    __tablename__ = "broadcast_delivery"
    __table_args__ = (
        UniqueConstraint("broadcast_id", "chat_id", name="uq_delivery_broadcast_chat"),
        Index("ix_delivery_broadcast_status", "broadcast_id", "status"),
        Index("ix_delivery_chat", "chat_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    broadcast_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("broadcast.id", ondelete="CASCADE"), nullable=False
    )
    chat_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("chats.id", ondelete="CASCADE"), nullable=False
    )
    external_chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    external_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[DeliveryStatus] = mapped_column(
        SAEnum(DeliveryStatus, name="delivery_status"),
        nullable=False, default=DeliveryStatus.pending,
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    broadcast: Mapped[Broadcast] = relationship(back_populates="deliveries")
