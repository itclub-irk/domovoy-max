# Домовой Макс

Мультитенантная платформа для управления домовыми чатами в MAX: модерация сообщений, антифишинг, экстренные ответы, массовые рассылки и единая админка для управляющих компаний.

Проект развивается в [IT Club Irkutsk](https://github.com/itclub-irk). Это независимая разработка, не аффилированная с MAX.

## Возможности

- несколько УК и несколько ботов в одной установке, изоляция данных по `tenant_id`;
- роли SuperAdmin, TenantAdmin, Operator и Viewer;
- JWT access/refresh, refresh в HttpOnly-cookie, двухфакторная аутентификация TOTP;
- модерация словаря и фишинговых ссылок, белые списки, предупреждения и прогрессивные санкции;
- мягкая блокировка через удаление сообщений: публичный MAX Bot API не предоставляет отдельный mute;
- сегментированные и отложенные рассылки, вложения, редактирование и отзыв;
- справочник аварийных служб и ответы по триггерам;
- заявки на вступление, представители УК, региональные списки и антискам;
- аудит действий, статистика и экспорт данных тенанта;
- опциональный ИИ-помощник через совместимый Ollama endpoint.

## Архитектура

```text
MAX Bot API
    │
    ▼
FastAPI adapter ── PostgreSQL 16
    │              Redis 7
    ▼
React admin SPA ── nginx
```

- `backend/` — FastAPI, async SQLAlchemy, Alembic, адаптеры MAX и фоновые задачи.
- `frontend-app/` — React, TypeScript, Vite, Tailwind и TanStack Query.
- `nginx/` — reverse proxy, security headers, локальная и HTTPS-конфигурации.
- `deploy/` — пример окружения, установка, экспорт тенанта и эксплуатационный runbook.
- `docker-compose.yml` — PostgreSQL, Redis, backend, frontend и nginx; certbot включается production-профилем.

## Быстрый запуск

Требования: Docker Engine с Compose plugin. Для production рекомендуется Ubuntu 22.04+, 4 vCPU, 8 GB RAM и 80 GB SSD.

1. Скопируйте шаблон окружения и замените все `change_me_*`:

   ```bash
   cp deploy/.env.example .env
   openssl rand -hex 32  # JWT_SECRET и ADMIN_API_TOKENS: отдельное значение для каждой переменной
   ```

   `PLATFORM_FERNET_KEY` генерируется отдельно:

   ```bash
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
   ```

2. Запустите сервисы и примените миграции:

   ```bash
   docker compose up -d --build
   docker compose exec -T web alembic upgrade head
   docker compose exec -T web python -m app.scripts.seed_demo
   ```

3. В `.env` задайте `SEED_SUPERADMIN_EMAIL` и `SEED_SUPERADMIN_PASSWORD`, затем перезапустите backend:

   ```bash
   docker compose restart web
   ```

   После первого входа смените пароль, включите 2FA и удалите начальные `SEED_SUPERADMIN_*` из `.env`.

4. Откройте `http://localhost`. Проверка backend:

   ```bash
   curl -fsS http://localhost/health
   ```

Демонстрационный тенант не содержит реального бота или чата. Подключение MAX выполняется через админку токеном вашего бота. Для HTTPS, обновлений и резервного копирования см. [deploy/RUNBOOK.md](deploy/RUNBOOK.md).

## Конфигурация

Основные переменные:

| Переменная | Назначение |
|---|---|
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | настройки PostgreSQL |
| `PLATFORM_FERNET_KEY` | шифрование токенов ботов в БД |
| `JWT_SECRET` | подпись access/refresh токенов |
| `ADMIN_API_TOKENS` | системные токены через запятую |
| `PLATFORM_BASE_URL` | внешний URL установки для писем и ссылок |
| `DEFAULT_TENANT_SLUG` | тенант по умолчанию, для demo — `demo` |
| `OLLAMA_BASE_URL`, `ALLOWED_AI_HOSTS` | опциональный ИИ-endpoint и allowlist |
| `SMTP_*` | опциональные уведомления по почте |

Не помещайте `.env`, токены ботов, пароли, выгрузки БД или персональные данные в git и GitHub Issues.

## Тесты и сборка

Backend:

```bash
cd backend
python -m venv .venv
# Linux/macOS: source .venv/bin/activate
# Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt pytest
pytest
```

Frontend:

```bash
cd frontend-app
npm ci
npm run build
```

## Вклад и безопасность

- [Как предложить изменение](CONTRIBUTING.md)
- [Правила поведения](CODE_OF_CONDUCT.md)
- [Как сообщить об уязвимости](SECURITY.md)
- [История изменений](CHANGELOG.md)

Не создавайте публичный issue для неисправленной уязвимости. Используйте Private Vulnerability Reporting на вкладке Security.

## Лицензия

Основной код — [AGPL-3.0](LICENSE). Сторонние материалы и их лицензии перечислены в [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md). Название и логотипы MAX не передаются по этой лицензии.
