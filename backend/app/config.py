from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.services.url_guard import validate_ai_base_url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    log_level: str = "INFO"
    # Swagger/ReDoc по умолчанию выключены (прод-профиль). Включаются явно:
    # DOCS_ENABLED=true в .env. /openapi.json остаётся доступным всегда —
    # его используют smoke-проверки и клиенты генерации SDK.
    docs_enabled: bool = False
    database_url: str = (
        "postgresql+asyncpg://chatbot:changeme@postgres:5432/chatbot_max"
    )
    redis_url: str = "redis://redis:6379/0"
    max_bot_token_test: str = ""
    # PoC модерации: chat_id, в котором применяется фильтр. Пусто = отключено.
    # В нашем тестовом групповом чате chat_id отрицательный.
    moderation_chat_id: int | None = None
    moderation_dict_path: str = "app/seed/profanity_ru.txt"

    # PoC справочника экстренных служб (Бот №2)
    emergency_chat_id: int | None = None
    emergency_config_path: str = "app/seed/emergency.yaml"
    emergency_timezone: str = "Europe/Moscow"

    # Шифрование токенов ботов at-rest (Fernet, base64 32 байта).
    # Если пусто на проде — приложение должно отказаться стартовать.
    # На пилоте — генерируется один раз через `gen-fernet` и кладётся в .env.
    platform_fernet_key: str = ""

    # Список MAX user_id, которым разрешены чат-команды (через запятую).
    # На пилоте — мы сами. После полноценного RBAC будет браться из users-таблицы.
    admin_external_user_ids: str = ""

    # Rate limit отправки сообщений в MAX через бот: ≤30 rps в публичной доке,
    # с 10% запасом ставим 25.
    max_api_rps: int = 25

    # Watchdog поллеров: период обхода реестра адаптеров и backoff рестарта.
    # Падение `MaxAdapter.run()` (сеть/get_me) иначе оставляет бота мёртвым
    # до рестарта web-приложения.
    poller_watchdog_interval_sec: int = 60
    poller_restart_backoff_initial_sec: int = 30
    poller_restart_backoff_max_sec: int = 300
    # Сколько секунд адаптер должен прожить, чтобы считать рестарт успешным
    # и сбросить накопленный backoff.
    poller_restart_stable_sec: int = 300
    # После стольких рестартов подряд без стабильной работы — error-алерт.
    poller_restart_dead_after: int = 5

    # Startup-reaper рассылок: `status='sending'` старше N минут (зависли из-за
    # рестарта web посреди рассылки) переводятся в `failed`. Не requeue —
    # чтобы не задвоить доставку.
    broadcast_reap_stale_sending_minutes: int = 30

    # Базовый URL MAX Bot API. МАКС переводит платформу с platform-api.max.ru на
    # platform-api2.max.ru (уведомление 2026-06-24, дедлайн 2026-07-19, после —
    # старый хост выводится из эксплуатации). Новый хост отдаёт TLS-сертификат
    # НУЦ Минцифры — соответствующие CA добавлены в trust store образа (Dockerfile).
    # Применяется через app.services.max_factory.make_max_bot.
    max_api_url: str = "https://platform-api2.max.ru"

    # X-Admin-Token для системных скриптов / curl: эквивалент superadmin без
    # user-context. `admin_api_tokens` — основной список (через запятую): можно
    # держать несколько и отзывать по одному через env. Каждый успешный
    # вызов пишется в audit_log как `admin_token.call`.
    admin_api_tokens: str = ""
    # Устаревший одиночный токен — оставлен для совместимости; при
    # использовании пишется deprecation-warning. Перенесите значение в
    # ADMIN_API_TOKENS.
    admin_api_token: str = ""

    # JWT для админ-панели (логин email+password → access+refresh).
    # Секрет генерируется один раз и кладётся в .env.
    jwt_secret: str = ""
    jwt_algorithm: str = "HS256"
    jwt_access_ttl_minutes: int = 15
    jwt_refresh_ttl_days: int = 7
    # Refresh-токен отдаётся httpOnly-cookie, а не в теле ответа.
    # Secure=true на проде (HTTPS). Для локальной отладки по http://localhost
    # браузеры Secure-cookie на localhost допускают, но можно выключить явно.
    auth_cookie_secure: bool = True

    # При первом старте создаётся superadmin с этими creds (если нет ни одного user).
    # На проде задаются один раз, потом можно очистить из env.
    seed_superadmin_email: str = ""
    seed_superadmin_password: str = ""

    # Тенант для локального demo-seed. Боевые установки используют собственный slug.
    default_tenant_slug: str = "demo"

    # ИИ-помощник (Ollama внутри контура).
    # Per-tenant включение — в tenants.settings.ai_enabled.
    # Модель можно заменить через OLLAMA_DEFAULT_MODEL.
    # `think:false` для qwen3-серии передаётся в payload.
    ollama_base_url: str = "http://ollama:11434"
    # Приватные/loopback адреса и docker-имена должны быть явно разрешены.
    allowed_ai_hosts: str = "ollama"
    ollama_default_model: str = "qwen3.5:4b"
    ollama_timeout_sec: int = 8

    # SMTP для уведомлений tenant_admin'ам (заявки на разблокировку и т.п.).
    # Если smtp_host пуст — отправка no-op с warning (graceful degradation).
    # Базовый URL платформы — для ссылок в письмах.
    platform_base_url: str = "http://localhost"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""            # если пусто — берём smtp_user
    smtp_from_name: str = "Домовой Макс"
    smtp_tls: bool = False         # True = SMTP_SSL (465)
    smtp_starttls: bool = True     # True = STARTTLS поверх 587
    smtp_timeout_sec: int = 10

    # Ретенция эксплуатационных данных: старые записи удаляются батчами,
    # чтобы не держать долгих транзакций и не пухнуть без границ.
    # Текст нарушений обнуляется (запись нужна для статистики), логи — удаляются.
    retention_violation_text_days: int = 90
    retention_ai_log_days: int = 90
    retention_audit_log_days: int = 365
    retention_trigger_log_days: int = 180
    retention_batch_size: int = 500
    # Период между прогонами: сутки. Первый прогон — на старте приложения.
    retention_run_interval_sec: int = 86400

    # Ежедневные снапшоты аналитики (`stats_daily`): при старте — backfill
    # пропущенных дней, дальше раз в сутки пересчёт вчерашнего дня.
    stats_enabled: bool = True
    stats_backfill_days: int = 90
    stats_run_interval_sec: int = 86400

    # Сторожевой job кражи токена бота: раз в N секунд сверяет `get_me()` /
    # `get_subscriptions()` с БД. Любая webhook-подписка — аномалия (платформа
    # работает long-polling'ом), расхождение identity — тоже. Алерты (audit +
    # error) антиспамятся через Redis на бота не чаще раза в час.
    bot_token_watch_enabled: bool = True
    bot_token_watch_interval_sec: int = 900
    bot_token_watch_alert_cooldown_sec: int = 3600

    # Heartbeat длительных job'ов (рассылки, kick/promote/sync). Процесс,
    # упавший посреди job'а, оставляет мету в `running` навсегда — reaper
    # переводит такие в `failed` и освобождает per-tenant лок.
    job_heartbeat_interval_sec: int = 10
    # heartbeat считается протухшим, если не обновлялся дольше этого времени
    # (7 пропущенных тактов — часть тактов теряется на паузах GC/сети).
    job_heartbeat_stale_sec: int = 75
    job_reaper_interval_sec: int = 60

    # Кэш результата маршрутизации (bot_id, external_chat_id) → Route.
    # Только позитивный кэш; approve/disable/переименование чата его гасят.
    route_cache_ttl_sec: int = 45

    @model_validator(mode="after")
    def _validate_ai_url(self):
        # Fail-fast на старте: неверный OLLAMA_BASE_URL (опечатка, подмена env)
        # не должен превращать бэкенд в SSRF-прокси.
        validate_ai_base_url(self.ollama_base_url, self.allowed_ai_hosts)
        return self


settings = Settings()
