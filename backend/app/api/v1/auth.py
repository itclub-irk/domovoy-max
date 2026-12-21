"""REST API: аутентификация.

Логин по email+password (+TOTP) → access в теле ответа, refresh — в
httpOnly-cookie, чтобы XSS не мог прочитать 7-дневный токен.
Refresh одноразовый: `/refresh` гасит предъявленный refresh (jti в Redis-
denylist) и ставит новую пару; повторное предъявление погашенного токена —
признак кражи, отзываются все сессии пользователя.
`/logout` гасит refresh на сервере и очищает cookie. Массовый отзыв (смена
пароля, reset, отключение 2FA) — bump эпохи в `services/refresh_tokens`:
гасит и refresh, и уже выданные access (у обоих есть `ver`). Redis
недоступен → проверки отзыва проваливаются в fail-open, массового
разлогина нет.

CSRF: `/login`, `/refresh`, `/logout` требуют заголовок
`X-Requested-With: XMLHttpRequest` — кросс-сайтовая форма его не выставит,
а cross-origin fetch упрётся в preflight (CORS не разрешён). Для cookie-
эндпоинтов `SameSite=Lax` + этот заголовок — достаточная защита.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Annotated

import structlog
from fastapi import (
    APIRouter,
    Cookie,
    Depends,
    Header,
    HTTPException,
    Request,
    Response,
    status,
)
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.deps import RedisDep, SessionDep
from app.config import settings
from app.db.models.core import Tenant, User, UserRole
from app.services import login_throttle as throttle
from app.services import refresh_tokens
from app.services.auth_cookies import (
    REFRESH_COOKIE_NAME,
    clear_refresh_cookie,
    set_refresh_cookie,
)
from app.services.auth import (
    JWTError,
    create_token,
    decode_token,
    generate_totp_secret,
    hash_password,
    totp_provisioning_uri,
    verify_password,
    verify_totp,
)

log = structlog.get_logger()

router = APIRouter(prefix="/auth", tags=["auth"])


# ─── Schemas ──────────────────────────────────────────────────────────────


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    password: str = Field(min_length=1, max_length=256)
    totp: str | None = None


class TokenPair(BaseModel):
    """Ответ login/refresh. Refresh здесь НЕТ — он уходит только в cookie."""
    access: str
    access_expires_in: int  # seconds
    role: UserRole
    email: str
    tenant_slug: str
    must_change_password: bool


@dataclass(frozen=True)
class _IssuedTokens:
    """Пара токенов внутри обработчика: refresh нужен, чтобы поставить cookie."""
    response: TokenPair
    refresh: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=8, max_length=256)


class Setup2FAResponse(BaseModel):
    secret: str
    provisioning_uri: str
    qr_text: str


class Setup2FARequest(BaseModel):
    # Обязателен только при перевыпуске секрета уже включённого 2FA:
    # без действующего кода угнанный access-токен не должен снимать 2FA.
    totp: str | None = Field(default=None, max_length=10)


class Confirm2FARequest(BaseModel):
    totp: str = Field(min_length=4, max_length=10)


# ─── Helpers ──────────────────────────────────────────────────────────────


#: Кастомный заголовок, который обязаны присылать cookie-эндпоинты.
#: Обычная HTML-форма его выставить не может, а cross-origin fetch — только
#: после успешного CORS-preflight, которого у нас нет. Это CSRF-барьер без
#: double-submit-токена: проще и достаточно для same-origin SPA.
CSRF_HEADER = "X-Requested-With"
CSRF_HEADER_VALUE = "XMLHttpRequest"


async def require_csrf_header(
    x_requested_with: Annotated[str | None, Header(alias=CSRF_HEADER)] = None,
) -> None:
    """Отклонить запрос без `X-Requested-With: XMLHttpRequest` (403)."""
    if (x_requested_with or "").strip().lower() != CSRF_HEADER_VALUE.lower():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Требуется заголовок {CSRF_HEADER}: {CSRF_HEADER_VALUE}",
        )


async def _load_user_by_email(session: AsyncSession, email: str) -> User | None:
    """Юзер по email. Вход глобальный — кабинет не выбирается, ищем по всем.

    Уникальность в БД — (tenant_id, email), т.е. один email в разных кабинетах
    технически возможен (легаси-данные, заведённые до глобальной проверки в
    create_user / create_tenant). Такой дубль ронял scalar_one_or_none в
    MultipleResultsFound → 500 и потерю доступа сразу в оба кабинета. Отдаём
    диагностируемую ошибку вместо 500.
    """
    rows = (
        await session.execute(
            select(User)
            .where(User.email == email.strip().lower(), User.is_active.is_(True))
            .limit(2)
        )
    ).scalars().all()
    if len(rows) > 1:
        log.error("auth.duplicate_email_login_blocked", email=email.strip().lower())
        raise HTTPException(
            status_code=409,
            detail="Этот email заведён в нескольких кабинетах — вход неоднозначен. "
                   "Обратитесь к администратору платформы.",
        )
    return rows[0] if rows else None


async def _load_tenant(session: AsyncSession, tenant_id: uuid.UUID) -> Tenant:
    t = (await session.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    if t is None:
        raise HTTPException(status_code=500, detail="Tenant not found for user")
    return t


def _tokens_for(user: User, tenant_slug: str, *, refresh_epoch: int = 0) -> _IssuedTokens:
    access = create_token(
        user_id=user.id, tenant_id=user.tenant_id, role=user.role.value, token_type="access",
        refresh_epoch=refresh_epoch,
    )
    refresh = create_token(
        user_id=user.id, tenant_id=user.tenant_id, role=user.role.value, token_type="refresh",
        refresh_epoch=refresh_epoch,
    )
    return _IssuedTokens(
        response=TokenPair(
            access=access,
            access_expires_in=settings.jwt_access_ttl_minutes * 60,
            role=user.role,
            email=user.email,
            tenant_slug=tenant_slug,
            must_change_password=bool(getattr(user, "must_change_password", False)),
        ),
        refresh=refresh,
    )


def _client_ip(request: Request) -> str:
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _locked_error(retry_after: int, *, scope: str) -> HTTPException:
    unblock_at = datetime.now(tz=timezone.utc) + timedelta(seconds=retry_after)
    what = "ввода кода 2FA" if scope == throttle.TWOFA_POLICY.scope else "входа"
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail=(
            f"Слишком много неудачных попыток {what}. "
            f"Повторите после {unblock_at:%H:%M} UTC."
        ),
        headers={"Retry-After": str(retry_after)},
    )


async def _verify_totp_guarded(
    redis,
    *,
    email: str,
    ip: str,
    secret: str,
    code: str,
    detail: str,
    failure_status: int = 400,
) -> None:
    """Проверка кода 2FA с общим счётчиком неудач (5 → блокировка 15 минут)."""
    retry_after = await throttle.lock_remaining(
        redis, throttle.TWOFA_POLICY, email=email, ip=ip
    )
    if retry_after:
        raise _locked_error(retry_after, scope=throttle.TWOFA_POLICY.scope)
    if not verify_totp(secret, code):
        retry_after = await throttle.register_failure(
            redis, throttle.TWOFA_POLICY, email=email, ip=ip
        )
        if retry_after:
            raise _locked_error(retry_after, scope=throttle.TWOFA_POLICY.scope)
        raise HTTPException(status_code=failure_status, detail=detail)
    await throttle.reset_failures(redis, throttle.TWOFA_POLICY, email=email, ip=ip)


# ─── Endpoints ────────────────────────────────────────────────────────────


@router.post(
    "/login", response_model=TokenPair, dependencies=[Depends(require_csrf_header)]
)
async def login(
    payload: LoginRequest,
    session: SessionDep,
    request: Request,
    redis: RedisDep,
    response: Response,
):
    email = payload.email.strip().lower()
    ip = _client_ip(request)

    retry_after = await throttle.lock_remaining(
        redis, throttle.PASSWORD_POLICY, email=email, ip=ip
    )
    if retry_after:
        raise _locked_error(retry_after, scope=throttle.PASSWORD_POLICY.scope)

    user = await _load_user_by_email(session, payload.email)
    # Замедление timing-атак: всегда verify даже при отсутствии user.
    valid_pw = verify_password(payload.password, user.password_hash if user else "")
    if not user or not valid_pw or not user.password_hash:
        retry_after = await throttle.register_failure(
            redis, throttle.PASSWORD_POLICY, email=email, ip=ip
        )
        if retry_after:
            raise _locked_error(retry_after, scope=throttle.PASSWORD_POLICY.scope)
        raise HTTPException(status_code=401, detail="Неверный email или пароль")

    if user.totp_enabled and user.totp_secret:
        if not payload.totp:
            raise HTTPException(status_code=401, detail="Требуется код 2FA")
        await _verify_totp_guarded(
            redis,
            email=email,
            ip=ip,
            secret=user.totp_secret,
            code=payload.totp,
            detail="Неверный код 2FA",
        )

    await throttle.reset_failures(redis, throttle.PASSWORD_POLICY, email=email, ip=ip)

    user.last_login_at = datetime.now(tz=timezone.utc)
    tenant = await _load_tenant(session, user.tenant_id)
    await session.commit()

    epoch = await refresh_tokens.current_epoch(redis, user.id)
    issued = _tokens_for(user, tenant.slug, refresh_epoch=epoch or 0)
    set_refresh_cookie(response, issued.refresh)
    return issued.response


@router.post(
    "/refresh", response_model=TokenPair, dependencies=[Depends(require_csrf_header)]
)
async def refresh_token(
    session: SessionDep,
    redis: RedisDep,
    response: Response,
    refresh_cookie: Annotated[str | None, Cookie(alias=REFRESH_COOKIE_NAME)] = None,
):
    """Ротация refresh из httpOnly-cookie: старое значение гасится, ставится новое.

    Порядок проверок:
    1. cookie есть, подпись/тип/срок JWT;
    2. эпоха пользователя (массовый отзыв) — fail-open при Redis down;
    3. атомарное погашение jti (SET NX): повтор погашенного → reuse
       detection, отзываем все сессии пользователя.
    """
    if not refresh_cookie:
        raise HTTPException(status_code=401, detail="Refresh cookie missing")
    try:
        data = decode_token(refresh_cookie, expected_type="refresh")
    except JWTError as exc:
        raise HTTPException(status_code=401, detail=str(exc))

    user_id = uuid.UUID(data["sub"])

    epoch = await refresh_tokens.current_epoch(redis, user_id)
    if refresh_tokens.epoch_outdated(data, epoch):
        log.warning("auth.refresh_epoch_outdated", user_id=str(user_id))
        raise HTTPException(status_code=401, detail="Refresh token revoked")

    claim = await refresh_tokens.claim(redis, token=refresh_cookie, payload=data)
    if claim is refresh_tokens.ClaimResult.reused:
        await refresh_tokens.revoke_all_for_user(redis, user_id)
        log.warning("auth.refresh_reuse_detected", user_id=str(user_id))
        raise HTTPException(
            status_code=401,
            detail="Refresh token reuse detected; all sessions revoked",
        )
    if claim is refresh_tokens.ClaimResult.logged_out:
        raise HTTPException(status_code=401, detail="Refresh token revoked")

    user = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="User inactive")

    tenant = await _load_tenant(session, user.tenant_id)
    # Redis был недоступен (epoch is None) — сохраняем прежнюю версию токена,
    # чтобы не понизить её и не погасить сессию, когда Redis вернётся.
    new_epoch = epoch if epoch is not None else int(data.get("ver") or 0)
    issued = _tokens_for(user, tenant.slug, refresh_epoch=new_epoch)
    set_refresh_cookie(response, issued.refresh)
    return issued.response


@router.post(
    "/logout", status_code=204, dependencies=[Depends(require_csrf_header)]
)
async def logout(
    redis: RedisDep,
    response: Response,
    refresh_cookie: Annotated[str | None, Cookie(alias=REFRESH_COOKIE_NAME)] = None,
):
    """Погасить refresh на сервере и очистить cookie.

    Идемпотентно: нет cookie / битый / истёкший токен — тоже 204 + cookie
    удаляется, чтобы клиент не зациклился на мёртвом токене.
    """
    if refresh_cookie:
        try:
            data = decode_token(refresh_cookie, expected_type="refresh")
        except JWTError:
            pass
        else:
            await refresh_tokens.revoke(redis, token=refresh_cookie, payload=data)
    clear_refresh_cookie(response)


# ─── 2FA / Password — действия от имени текущего пользователя ────────────
# Чтобы не плодить циркулярные импорты с deps, defer импорт current_user
# на момент вызова.

async def _resolve_current_user(
    authorization: str | None, session: AsyncSession, redis
) -> User:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Bearer token required")
    token = authorization.split(" ", 1)[1].strip()
    try:
        data = decode_token(token, expected_type="access")
    except JWTError as exc:
        raise HTTPException(status_code=401, detail=str(exc))
    user_id = uuid.UUID(data["sub"])
    user = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None or not user.is_active:
        raise HTTPException(status_code=401, detail="User inactive")
    epoch = await refresh_tokens.current_epoch(redis, user.id)
    if refresh_tokens.epoch_outdated(data, epoch):
        log.info("auth.access_epoch_outdated", user_id=str(user.id))
        raise HTTPException(status_code=401, detail="Token revoked")
    return user


@router.post("/change-password", status_code=204)
async def change_password(
    payload: ChangePasswordRequest,
    session: SessionDep,
    redis: RedisDep,
    authorization: Annotated[str | None, Header()] = None,
):
    user = await _resolve_current_user(authorization, session, redis)
    if not verify_password(payload.current_password, user.password_hash or ""):
        raise HTTPException(status_code=400, detail="Неверный текущий пароль")
    user.password_hash = hash_password(payload.new_password)
    user.must_change_password = False
    await session.commit()
    # Все прежние refresh и access (в т.ч. украденные) перестают действовать:
    # INCR эпохи гасит и access — текущий токен умирает сразу, не дожидаясь exp.
    await refresh_tokens.revoke_all_for_user(redis, user.id)


@router.post("/2fa/setup", response_model=Setup2FAResponse)
async def setup_2fa(
    session: SessionDep,
    request: Request,
    redis: RedisDep,
    payload: Setup2FARequest | None = None,
    authorization: Annotated[str | None, Header()] = None,
):
    """Генерирует TOTP secret и provisioning URI. Пока не активирует —
    активация после подтверждения первого кода (/2fa/enable).

    Если 2FA уже включена, перевыпуск секрета — это фактически снятие
    действующей защиты, поэтому требует текущий валидный код (403 без него).
    Иначе угнанный access-токен на 15 минут снимал бы 2FA навсегда.
    """
    user = await _resolve_current_user(authorization, session, redis)
    if user.totp_enabled:
        if payload is None or not payload.totp:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="2FA включена: для перевыпуска секрета нужен текущий код 2FA",
            )
        await _verify_totp_guarded(
            redis,
            email=user.email,
            ip=_client_ip(request),
            secret=user.totp_secret or "",
            code=payload.totp,
            detail="Неверный код 2FA",
            failure_status=status.HTTP_403_FORBIDDEN,
        )
    secret = generate_totp_secret()
    user.totp_secret = secret
    user.totp_enabled = False
    await session.commit()
    uri = totp_provisioning_uri(secret, email=user.email)
    return Setup2FAResponse(secret=secret, provisioning_uri=uri, qr_text=uri)


@router.post("/2fa/enable", status_code=204)
async def enable_2fa(
    payload: Confirm2FARequest,
    session: SessionDep,
    request: Request,
    redis: RedisDep,
    authorization: Annotated[str | None, Header()] = None,
):
    user = await _resolve_current_user(authorization, session, redis)
    if not user.totp_secret:
        raise HTTPException(status_code=400, detail="Сначала вызовите /2fa/setup")
    await _verify_totp_guarded(
        redis,
        email=user.email,
        ip=_client_ip(request),
        secret=user.totp_secret,
        code=payload.totp,
        detail="Неверный код подтверждения",
    )
    user.totp_enabled = True
    await session.commit()


@router.post("/2fa/disable", status_code=204)
async def disable_2fa(
    payload: Confirm2FARequest,
    session: SessionDep,
    request: Request,
    redis: RedisDep,
    authorization: Annotated[str | None, Header()] = None,
):
    user = await _resolve_current_user(authorization, session, redis)
    if not user.totp_enabled or not user.totp_secret:
        raise HTTPException(status_code=400, detail="2FA не включён")
    await _verify_totp_guarded(
        redis,
        email=user.email,
        ip=_client_ip(request),
        secret=user.totp_secret,
        code=payload.totp,
        detail="Неверный код подтверждения",
    )
    user.totp_enabled = False
    user.totp_secret = None
    await session.commit()
    # Снятие 2FA — повод разлогинить все прочие сессии.
    await refresh_tokens.revoke_all_for_user(redis, user.id)
