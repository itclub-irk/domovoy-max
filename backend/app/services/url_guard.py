"""Валидация внешних base-URL (SSRF-гвард).

Применяется к адресам, которые бэкенд сам вызывает по HTTP: сейчас — к
`ollama_base_url`. Правила:

- только http/https, без userinfo, без query/fragment, валидный порт;
- хост из белого списка разрешён всегда (в т.ч. приватный и короткое
  docker-имя вроде `ollama`);
- вне белого списка: приватные/loopback/link-local адреса запрещены,
  публичные разрешены, односоставные имена и нестандартные записи IP
  (decimal, hex) запрещены.

Задача — не дать опечатке или подмене env-переменной направить запросы
внутрь контура (169.254.169.254, 127.0.0.1, соседние сервисы).
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

# Сети, которые считаем внутренними. Глобальные адреса сюда не входят.
_INTERNAL_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "0.0.0.0/8",
        "100.64.0.0/10",
        "::/128",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)

_LOCAL_NAMES = {"localhost", "localhost.localdomain"}

# Доменное имя (не IP): только буквы/цифры/дефис, метки через точку.
_HOSTNAME_RE = re.compile(
    r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$"
)
# Всё, что похоже на нестандартную запись IP (0x7f.1, 017700000001, 2130706433).
_IPLIKE_RE = re.compile(r"^[0-9a-fx.]+$")


def parse_allowed_hosts(value: str | list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    """Разобрать `10.0.0.1, ollama` (env) в кортеж нормализованных хостов."""
    if value is None:
        return ()
    items = value if isinstance(value, (list, tuple)) else value.split(",")
    return tuple(
        h.strip().strip("[]").lower()
        for h in items
        if isinstance(h, str) and h.strip()
    )


def _is_internal_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    # IPv4-mapped IPv6 (::ffff:127.0.0.1) проверяем по вложенному IPv4.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip.version == net.version and ip in net for net in _INTERNAL_NETWORKS)


def validate_ai_base_url(url: str, allowed_hosts: str | list[str] | tuple[str, ...] | None = None) -> str:
    """Проверить base-URL и вернуть его как есть (нормализованный strip).

    Бросает ValueError с понятным текстом — pydantic-валидатор превращает его
    в ValidationError при старте приложения.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("URL ИИ-сервиса не задан")

    raw = url.strip()
    parts = urlsplit(raw)

    if parts.scheme.lower() not in {"http", "https"}:
        raise ValueError(f"URL ИИ-сервиса: допустимы только http/https, получено '{parts.scheme}'")
    if parts.username is not None or parts.password is not None:
        raise ValueError("URL ИИ-сервиса не должен содержать логин/пароль")
    if parts.query or parts.fragment:
        raise ValueError("URL ИИ-сервиса не должен содержать query или fragment")

    host = (parts.hostname or "").strip().strip("[]").lower().rstrip(".")
    if not host:
        raise ValueError("URL ИИ-сервиса: не указан хост")

    try:
        parts.port  # noqa: B018 — свойство бросает ValueError на невалидном порте
    except ValueError as exc:
        raise ValueError(f"URL ИИ-сервиса: невалидный порт ({exc})") from exc

    whitelist = set(parse_allowed_hosts(allowed_hosts))
    if host in whitelist:
        return raw

    if host in _LOCAL_NAMES:
        raise ValueError(
            f"URL ИИ-сервиса: хост '{host}' локальный и не входит в ALLOWED_AI_HOSTS"
        )

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        # Не IP. Разрешаем только нормальное доменное имя с точкой.
        if not _HOSTNAME_RE.match(host):
            raise ValueError(f"URL ИИ-сервиса: недопустимое имя хоста '{host}'") from None
        if _IPLIKE_RE.match(host):
            raise ValueError(
                f"URL ИИ-сервиса: нестандартная запись адреса '{host}' запрещена"
            )
        if "." not in host:
            raise ValueError(
                f"URL ИИ-сервиса: короткое имя '{host}' допустимо только через ALLOWED_AI_HOSTS"
            )
        return raw

    if _is_internal_ip(ip):
        raise ValueError(
            f"URL ИИ-сервиса: внутренний адрес {host} не входит в ALLOWED_AI_HOSTS"
        )
    return raw
