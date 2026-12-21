"""Общие зависимости REST API v1.

На пилоте поддерживаются ДВА способа авторизации:
1. **Bearer JWT** (Authorization: Bearer ...) — для UI и пользовательских клиентов.
2. **X-Admin-Token** — для системных скриптов / curl. Эквивалент роли superadmin
   без привязки к user-context. После полного перехода на UI можно отключить.

X-Admin-Token для системных вызовов:
- допустимые токены — `ADMIN_API_TOKENS` (список через запятую). Ротация —
  удалить старый и добавить новый в env, перезапустить web; редеплой кода
  не нужен;
- `ADMIN_API_TOKEN` (единственный) поддержан как устаревший fallback:
  при использовании пишется warning `admin_token.deprecated_fallback_used`;
- каждый успешный вызов с токеном пишется в `audit_log` (`admin_token.call`:
  метод, путь, IP, фингерпринт токена, источник env/legacy). tenant_id NULL —
  это системное действие без user-context;
- отказ (неверный токен) намеренно не аудируется: запись в БД до
  аутентификации — бесплатный write-amplification для любого сканера.

RBAC: 4 роли — superadmin, tenant_admin, operator, viewer.
Хелперы `require_role(min_role)`, `require_admin_or_op` и т.п. — для гранулярных проверок.
"""

from __future__ import annotations

import hashlib
import hmac
import uuid
from dataclasses import dataclass
from typing import Annotated, AsyncIterator

import structlog
from fastapi import Depends, Header, HTTPException, Request, status
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db.models.core import Tenant, User, UserRole
from app.db.session import AsyncSessionLocal
from app.services import refresh_tokens
from app.services.audit_service import write_audit_autocommit
from app.services.auth import JWTError, decode_token

log = structlog.get_logger()


async def get_session() -> AsyncIterator[AsyncSession]:
    async with AsyncSessionLocal() as s:
        yield s


SessionDep = Annotated[AsyncSession, Depends(get_session)]


async def get_redis() -> AsyncIterator[Redis | None]:
    """Ленивый Redis-клиент на запрос.

    Соединение устанавливается при первой команде, поэтому недоступный Redis
    не ломает создание зависимости — вызывающий код решает, как деградировать
    (см. login_throttle: fail-open с логом auth.redis_unavailable).
    """
    client: Redis | None = None
    try:
        client = Redis.from_url(settings.redis_url, decode_responses=True)
    except Exception as exc:
        log.error("redis.client_init_failed", error=str(exc))
    try:
        yield client
    finally:
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass


RedisDep = Annotated[Redis | None, Depends(get_redis)]


# ─── Principal: кем пользователь представляется системе ─────────────────


_ROLE_RANK = {
    UserRole.viewer: 0,
    UserRole.operator: 1,
    UserRole.tenant_admin: 2,
    UserRole.superadmin: 3,
}


@dataclass
class Principal:
    """Активный пользовательский контекст текущего запроса."""
    user_id: uuid.UUID | None  # None для X-Admin-Token (без user-context)
    tenant_id: uuid.UUID
    role: UserRole
    is_admin_token: bool = False  # фолбэк через системный токен
    email: str | None = None

    def at_least(self, role: UserRole) -> bool:
        return _ROLE_RANK[self.role] >= _ROLE_RANK[role]


async def _principal_from_jwt(
    token: str, session: AsyncSession, redis: Redis | None
) -> Principal | None:
    try:
        data = decode_token(token, expected_type="access")
    except JWTError:
        return None
    try:
        user_id = uuid.UUID(data["sub"])
    except Exception:
        return None
    user = (
        await session.execute(select(User).where(User.id == user_id))
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        return None
    # Массовый отзыв (смена пароля, снятие 2FA, reuse detection) повышает эпоху
    # пользователя: access со старой `ver` гасится сразу, не дожидаясь exp.
    epoch = await refresh_tokens.current_epoch(redis, user.id)
    if refresh_tokens.epoch_outdated(data, epoch):
        log.info("auth.access_epoch_outdated", user_id=str(user.id))
        return None
    return Principal(
        user_id=user.id,
        tenant_id=user.tenant_id,
        role=user.role,
        email=user.email,
        is_admin_token=False,
    )


def _configured_admin_tokens() -> list[str]:
    """Список допустимых системных токенов из ADMIN_API_TOKENS."""
    raw = settings.admin_api_tokens or ""
    return [t.strip() for t in raw.split(",") if t.strip()]


def _match_admin_token(candidate: str) -> str | None:
    """Источник совпавшего токена: 'env' | 'legacy' | None (не подошёл).

    Сравнение с каждым токеном — `hmac.compare_digest` (без timing-утечки).
    Все токены проверяются без раннего выхода.
    """
    matched: str | None = None
    for token in _configured_admin_tokens():
        if hmac.compare_digest(candidate, token):
            matched = "env"
    if matched is None and settings.admin_api_token:
        if hmac.compare_digest(candidate, settings.admin_api_token):
            matched = "legacy"
    return matched


def _token_fingerprint(token: str) -> str:
    """Короткий хэш токена для audit_log — сам секрет в журнал не попадает."""
    return hashlib.sha256(token.encode()).hexdigest()[:12]


async def _audit_admin_token_call(
    *, request: Request, token: str, source: str
) -> None:
    """Записать вызов по X-Admin-Token в audit_log (`admin_token.call`).

    Аудит не должен ронять системные вызовы (создание тенанта и т.п.): при
    ошибке пишем error-лог и продолжаем. Иначе сбой БД/аудита превратился бы
    в отказ API для скриптов.
    """
    method = request.method
    path = request.url.path
    ip = request.client.host if request.client else None
    try:
        await write_audit_autocommit(
            tenant_id=None,
            actor_user_id=None,
            action="admin_token.call",
            target_type="endpoint",
            target_id=f"{method} {path}",
            payload={
                "method": method,
                "path": path,
                "token_fp": _token_fingerprint(token),
                "source": source,
            },
            ip=ip,
        )
    except Exception as exc:
        log.error(
            "admin_token.audit_failed", method=method, path=path, error=str(exc)
        )


async def _principal_from_admin_token(session: AsyncSession) -> Principal:
    """X-Admin-Token прошёл проверку — нужен tenant_id из default-тенанта."""
    tenant = (
        await session.execute(
            select(Tenant).where(Tenant.slug == settings.default_tenant_slug)
        )
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(
            status_code=500,
            detail=f"Default tenant '{settings.default_tenant_slug}' not found",
        )
    return Principal(
        user_id=None,
        tenant_id=tenant.id,
        role=UserRole.superadmin,
        is_admin_token=True,
        email=None,
    )


async def get_principal(
    request: Request,
    session: SessionDep,
    redis: RedisDep,
    authorization: Annotated[str | None, Header()] = None,
    x_admin_token: Annotated[str | None, Header(alias="X-Admin-Token")] = None,
) -> Principal:
    # 1. JWT (приоритет)
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        p = await _principal_from_jwt(token, session, redis)
        if p is not None:
            return p
        raise HTTPException(status_code=401, detail="Invalid or expired Bearer token")

    # 2. X-Admin-Token (system fallback)
    if x_admin_token:
        if not _configured_admin_tokens() and not settings.admin_api_token:
            raise HTTPException(
                status_code=503,
                detail="ADMIN_API_TOKENS / ADMIN_API_TOKEN are not configured on server",
            )
        source = _match_admin_token(x_admin_token)
        if source is None:
            # Отказ не аудируем: см. docstring модуля (write-amplification).
            raise HTTPException(status_code=401, detail="Invalid X-Admin-Token")
        if source == "legacy":
            log.warning(
                "admin_token.deprecated_fallback_used",
                hint="ADMIN_API_TOKEN устарел; перенесите токен в ADMIN_API_TOKENS",
                token_fp=_token_fingerprint(x_admin_token),
            )
        principal = await _principal_from_admin_token(session)
        await _audit_admin_token_call(
            request=request, token=x_admin_token, source=source
        )
        return principal

    raise HTTPException(status_code=401, detail="Authentication required")


PrincipalDep = Annotated[Principal, Depends(get_principal)]


# ─── RBAC: проверки роли ────────────────────────────────────────────────


def require_role(min_role: UserRole):
    """Возвращает зависимость, которая принимает principal и проверяет роль."""
    async def _check(p: Principal = Depends(get_principal)) -> Principal:
        if not p.at_least(min_role):
            raise HTTPException(
                status_code=403,
                detail=f"Требуется роль {min_role.value} или выше (текущая: {p.role.value})",
            )
        return p
    return _check


# Готовые алиасы для эндпоинтов:
ViewerDep  = Annotated[Principal, Depends(require_role(UserRole.viewer))]
OperatorDep = Annotated[Principal, Depends(require_role(UserRole.operator))]
TenantAdminDep = Annotated[Principal, Depends(require_role(UserRole.tenant_admin))]
SuperAdminDep = Annotated[Principal, Depends(require_role(UserRole.superadmin))]


# Backwards-compat alias: bывший `AdminDep` теперь = «любой авторизованный».
# Реальные проверки делаем через PrincipalDep + явные require_role(...).
AdminDep = ViewerDep


# ─── Tenant context ─────────────────────────────────────────────────────


async def get_current_tenant(
    p: PrincipalDep,
    session: SessionDep,
) -> Tenant:
    tenant = (
        await session.execute(select(Tenant).where(Tenant.id == p.tenant_id))
    ).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found")
    return tenant


TenantDep = Annotated[Tenant, Depends(get_current_tenant)]
