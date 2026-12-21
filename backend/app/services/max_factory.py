"""Фабрика клиентов MAX Bot API.

Единая точка создания :class:`maxapi.Bot`. Задаёт базовый URL API из настроек
(:data:`settings.max_api_url`, по умолчанию ``https://platform-api2.max.ru``).

Контекст: МАКС переводит API с ``platform-api.max.ru`` на ``platform-api2.max.ru``
(уведомление от 2026-06-24, дедлайн 2026-07-19, после — старый адрес выводится из
эксплуатации). Новый хост отдаёт TLS-сертификат, подписанный НУЦ Минцифры
(Russian Trusted Root CA + Sub CA SSL RSA 2024), поэтому в образе backend в trust
store добавлены соответствующие CA (см. Dockerfile).

Все места, которым нужен экземпляр бота, обязаны использовать :func:`make_max_bot`,
а не конструировать ``Bot(token=...)`` напрямую — иначе запрос уйдёт на старый хост.
"""

from __future__ import annotations

from maxapi import Bot

from app.config import settings


def make_max_bot(token: str) -> Bot:
    """Создаёт :class:`maxapi.Bot` с актуальным базовым URL MAX API."""
    bot = Bot(token=token)
    bot.set_api_url(settings.max_api_url)
    return bot
