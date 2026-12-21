"""SMTP-уведомления через стандартный smtplib (без новых зависимостей).

Используется для оповещений `tenant_admin` УК о новых заявках на разблокировку
и (в перспективе) о новых заявках на ремонт, об одобрении чатов и т.п.

Graceful degradation: если SMTP не настроен в `.env` — функция возвращает False
и пишет warning. Никогда не падает (best-effort).

Использование:
    sent = await send_email(
        to=["admin@example.com"],
        subject="Новая заявка на разблокировку",
        body_text="Кто-то просит снять блокировку...",
    )
"""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr
from typing import Sequence

import structlog

from app.config import settings

log = structlog.get_logger()


def _build_message(
    *,
    to: Sequence[str],
    subject: str,
    body_text: str,
    body_html: str | None = None,
    from_email: str,
    from_name: str | None = None,
    reply_to: str | None = None,
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((from_name or "Домовой Макс", from_email))
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    if reply_to:
        msg["Reply-To"] = reply_to
    msg.set_content(body_text)
    if body_html:
        msg.add_alternative(body_html, subtype="html")
    return msg


def _send_sync(
    *,
    host: str,
    port: int,
    use_tls: bool,
    use_starttls: bool,
    user: str | None,
    password: str | None,
    msg: EmailMessage,
    timeout: float,
) -> None:
    """Синхронная отправка — вызывается через asyncio.to_thread."""
    ctx = ssl.create_default_context()
    if use_tls:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=timeout) as s:
            if user:
                s.login(user, password or "")
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=timeout) as s:
            s.ehlo()
            if use_starttls:
                s.starttls(context=ctx)
                s.ehlo()
            if user:
                s.login(user, password or "")
            s.send_message(msg)


async def send_email(
    *,
    to: Sequence[str],
    subject: str,
    body_text: str,
    body_html: str | None = None,
    reply_to: str | None = None,
) -> bool:
    """Отправить email активным tenant_admin'ам. Возвращает True если ушло.

    Если SMTP не настроен в `.env` — возвращает False с warning, не падает.
    """
    to = [t.strip() for t in to if t and t.strip()]
    if not to:
        return False

    host = (getattr(settings, "smtp_host", None) or "").strip()
    if not host:
        log.warning("email.skipped.no_smtp", to=to, subject=subject[:80])
        return False

    port = int(getattr(settings, "smtp_port", 587) or 587)
    user = (getattr(settings, "smtp_user", None) or "").strip() or None
    password = getattr(settings, "smtp_password", None) or None
    from_email = (getattr(settings, "smtp_from", None) or "").strip() or (user or "noreply@localhost")
    from_name = (getattr(settings, "smtp_from_name", None) or "").strip() or None
    use_tls = bool(getattr(settings, "smtp_tls", False))
    use_starttls = bool(getattr(settings, "smtp_starttls", True))
    timeout = float(getattr(settings, "smtp_timeout_sec", 10) or 10)

    msg = _build_message(
        to=to, subject=subject, body_text=body_text, body_html=body_html,
        from_email=from_email, from_name=from_name, reply_to=reply_to,
    )
    try:
        await asyncio.to_thread(
            _send_sync,
            host=host, port=port,
            use_tls=use_tls, use_starttls=use_starttls,
            user=user, password=password,
            msg=msg, timeout=timeout,
        )
        log.info("email.sent", to=to, subject=subject[:80])
        return True
    except Exception as exc:
        log.warning("email.send_failed", to=to, subject=subject[:80], error=str(exc))
        return False
