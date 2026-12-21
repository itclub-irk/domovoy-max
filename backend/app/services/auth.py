"""Auth-слой: bcrypt + JWT + TOTP.

На пилоте — простой email+password логин с опциональным TOTP. JWT
двухтокенный: короткий access (15 мин) в памяти JS + долгий refresh
(7 дней) в httpOnly-cookie (JS его не читает). Оба несут `jti` и `ver`
(эпоху пользователя): `ver` позволяет гасить access мгновенно при массовом
отзыве (смена пароля, снятие 2FA), не дожидаясь его exp. Ротация и отзыв
refresh — в services/refresh_tokens.
X-Admin-Token остаётся для системных скриптов как «виртуальный superadmin
без user-context»: каждый вызов аудируется, список токенов — ADMIN_API_TOKENS
(см. api/v1/deps.py).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

import jwt
import pyotp
import structlog
from passlib.context import CryptContext
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models.core import Tenant, User

log = structlog.get_logger()


# ─── Идентичность (email) ─────────────────────────────────────────────────


async def find_email_owner(
    session: AsyncSession, email: str
) -> tuple[uuid.UUID, str] | None:
    """(tenant_id, slug) тенанта, в котором email уже занят, иначе None.

    Вход в консоль — по одному email на всю платформу, без выбора кабинета
    (см. login), поэтому email обязан быть уникален ГЛОБАЛЬНО, а не в пределах
    тенанта: два юзера с одним email делают вход неоднозначным и ломают его
    сразу в обоих кабинетах. Отключённые учётки тоже считаем занятыми — иначе
    включение такой учётки позже создаст ту же неоднозначность.
    """
    return (
        await session.execute(
            select(Tenant.id, Tenant.slug)
            .join(User, User.tenant_id == Tenant.id)
            .where(User.email == email.strip().lower())
            .limit(1)
        )
    ).first()


# ─── Passwords ────────────────────────────────────────────────────────────

_pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")


def hash_password(plain: str) -> str:
    return _pwd_ctx.hash(plain)


def verify_password(plain: str, hashed: str) -> bool:
    if not plain or not hashed:
        return False
    try:
        return _pwd_ctx.verify(plain, hashed)
    except Exception:
        return False


# ─── JWT ──────────────────────────────────────────────────────────────────


TokenType = Literal["access", "refresh"]


def _jwt_secret() -> str:
    if not settings.jwt_secret:
        raise RuntimeError("JWT_SECRET is not configured")
    return settings.jwt_secret


def create_token(
    *,
    user_id: uuid.UUID,
    tenant_id: uuid.UUID,
    role: str,
    token_type: TokenType,
    refresh_epoch: int = 0,
) -> str:
    """JWT access/refresh.

    Оба несут `jti` (для refresh — одноразовость при ротации; для access —
    совместимость формата) и `ver` — эпоху пользователя, счётчик массового
    отзыва (см. services/refresh_tokens). Access проверяет `ver` при каждом
    запросе, поэтому массовый отзыв гасит и access, не дожидаясь exp.
    """
    now = datetime.now(tz=timezone.utc)
    ttl = (
        timedelta(minutes=settings.jwt_access_ttl_minutes)
        if token_type == "access"
        else timedelta(days=settings.jwt_refresh_ttl_days)
    )
    payload = {
        "sub": str(user_id),
        "tenant_id": str(tenant_id),
        "role": role,
        "type": token_type,
        "iat": int(now.timestamp()),
        "exp": int((now + ttl).timestamp()),
    }
    payload["jti"] = uuid.uuid4().hex
    payload["ver"] = int(refresh_epoch)
    return jwt.encode(payload, _jwt_secret(), algorithm=settings.jwt_algorithm)


class JWTError(Exception):
    pass


def decode_token(token: str, *, expected_type: TokenType) -> dict:
    try:
        payload = jwt.decode(
            token, _jwt_secret(), algorithms=[settings.jwt_algorithm]
        )
    except jwt.ExpiredSignatureError:
        raise JWTError("token expired")
    except jwt.InvalidTokenError as exc:
        raise JWTError(f"invalid token: {exc}")
    if payload.get("type") != expected_type:
        raise JWTError(f"expected {expected_type} token, got {payload.get('type')}")
    return payload


# ─── TOTP ─────────────────────────────────────────────────────────────────


def generate_totp_secret() -> str:
    return pyotp.random_base32()


def totp_provisioning_uri(secret: str, *, email: str, issuer: str = "Чат бот ЖКХ") -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name=issuer)


def verify_totp(secret: str, code: str) -> bool:
    if not secret or not code:
        return False
    try:
        return pyotp.TOTP(secret).verify(code.strip().replace(" ", ""), valid_window=1)
    except Exception:
        return False
