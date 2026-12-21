# Changelog

Проект использует [Semantic Versioning](https://semver.org/lang/ru/).

## [0.1.0] - 2026-12-21

Первый очищенный публичный снимок платформы.

### Добавлено

- FastAPI backend, React/TypeScript админка, PostgreSQL, Redis и Docker Compose.
- Мультитенантность, RBAC, JWT, HttpOnly refresh-cookie и TOTP 2FA.
- Модерация, антифишинг, санкции, экстренные ответы и рассылки.
- Региональные списки, представители УК, заявки на вступление и антискам.
- Аудит, аналитика, экспорт тенанта и on-premise runbook.
- GitHub CI, community health files, DCO и private vulnerability reporting.

### Безопасность

- Обновлены FastAPI/Starlette, cryptography и frontend-зависимости; `pip-audit` и `npm audit` не сообщают известных уязвимостей для подготовленного снимка.
- Прод-адреса, внутренние идентификаторы, клиентские документы и реальные скриншоты исключены.
- Словари без подтверждённой лицензии заменены списком LDNOOBW под CC BY 4.0.
