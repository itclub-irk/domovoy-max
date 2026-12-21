# AGENTS.md

## Назначение

Открытый репозиторий «Домовой Макс»: FastAPI/PostgreSQL/Redis backend, React/TypeScript frontend, Docker Compose и nginx.

## Правила изменений

- Не добавлять реальные токены, пароли, `.env`, SQL-дампы, логи, персональные данные, имена или идентификаторы реальных заказчиков.
- Примеры и seed-данные должны быть синтетическими; документационные адреса — `example.com`/`example.ru`.
- Сохранять tenant isolation, RBAC и audit для новых операций.
- Для изменений схемы добавлять Alembic-миграцию и тесты.
- Для новых зависимостей проверять лицензию и уязвимости; notices сторонних файлов сохранять.
- После изменения поведения обновлять README, runbook, docstrings и комментарии, которые описывают старое поведение.

## Проверки

Backend (из `backend/`):

```bash
pip install -r requirements.txt pytest
pytest -q
```

Frontend (из `frontend-app/`):

```bash
npm ci
npm run build
npm audit
```

Полный стек (из корня, с локальным `.env`):

```bash
docker compose config -q
docker compose up -d --build
docker compose exec -T web alembic upgrade head
docker compose exec -T web python -m app.scripts.seed_demo
curl -fsS http://localhost/health
```

Перед PR прогнать тесты, сборку, secret scan и проверку diff на конфиденциальные данные. Workflow для вкладчиков описан в `CONTRIBUTING.md`.
