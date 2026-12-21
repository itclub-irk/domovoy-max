"""Refresh-токен в httpOnly-cookie.

Refresh не отдаётся фронту в теле ответа: он живёт только в cookie с
атрибутом HttpOnly, поэтому XSS не может его прочитать. CSP и прочие меры
снижают вероятность XSS, но не заменяют это — 7-дневный токен в
localStorage превращал любую XSS в угон сессии.

Path ограничен auth-эндпоинтами: cookie не уходит на остальной API и в SPA.
SameSite=Lax — POST /refresh со своего origin работает, кросс-сайтовый POST
cookie не приложит. Дополнительно /refresh и /logout требуют кастомный
заголовок `X-Requested-With` (см. auth.require_csrf_header): его нельзя
выставить из кросс-сайтовой формы, а fetch с другого origin упрётся в
preflight, которого CORS-middleware не разрешает.
"""

from __future__ import annotations

from fastapi import Response

from app.config import settings

REFRESH_COOKIE_NAME = "chatbot_refresh"
# Префикс всех auth-эндпоинтов (router mounted at /api/v1, prefix /auth).
REFRESH_COOKIE_PATH = "/api/v1/auth"

_SECONDS_PER_DAY = 86400


def _max_age() -> int:
    return settings.jwt_refresh_ttl_days * _SECONDS_PER_DAY


def set_refresh_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=token,
        max_age=_max_age(),
        path=REFRESH_COOKIE_PATH,
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite="lax",
    )


def clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(
        key=REFRESH_COOKIE_NAME,
        path=REFRESH_COOKIE_PATH,
        httponly=True,
        secure=settings.auth_cookie_secure,
        samesite="lax",
    )
