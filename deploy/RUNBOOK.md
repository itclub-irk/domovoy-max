# Эксплуатация Домового Макса

Документ описывает установку на собственный сервер, HTTPS, обновления, резервное копирование и перенос тенанта. Все секреты задаются локально в `.env`; репозиторий содержит только шаблон.

## 1. Установка

Целевая конфигурация: Ubuntu 22.04+, Docker Engine с Compose plugin, открытые порты 80/443 для публичной установки.

Автоматическая установка:

```bash
sudo bash deploy/install.sh
```

Скрипт устанавливает Docker при отсутствии, копирует код в `/opt/domovoy-max`, создаёт `.env` со случайными секретами, собирает стек, применяет миграции и создаёт demo tenant. Перед запуском на общем сервере проверьте скрипт и адаптируйте каталог установки.

После установки:

1. Задайте внешний `PLATFORM_BASE_URL`.
2. Проверьте `docker compose exec -T web alembic current` и наличие demo tenant.
3. Временно задайте `SEED_SUPERADMIN_EMAIL` и `SEED_SUPERADMIN_PASSWORD`, выполните `docker compose restart web`.
4. Войдите в админку, смените пароль и включите 2FA.
5. Удалите `SEED_SUPERADMIN_*` из `.env` и перезапустите web.
6. Создайте тенант и добавьте токен вашего MAX-бота через UI.

## 2. HTTPS и certbot

`nginx/conf.d/default.conf` обслуживает локальный HTTP и ACME challenge. `default-ssl.conf.template` — шаблон production HTTPS.

1. Настройте DNS для домена и замените все `bot.example.ru` в шаблоне на свой домен.
2. Получите первый сертификат:

   ```bash
   docker compose --profile production run --rm certbot certonly --webroot \
     -w /var/www/certbot -d bot.example.ru --agree-tos -m admin@example.ru
   ```

3. Сохраните текущий HTTP config и включите HTTPS:

   ```bash
   cp nginx/conf.d/default.conf nginx/conf.d/default-local.conf.bak
   cp nginx/conf.d/default-ssl.conf.template nginx/conf.d/default.conf
   docker compose restart nginx
   docker compose --profile production up -d certbot
   ```

4. Проверьте `https://<домен>/health` и вход в админку.
5. Настройте еженедельный `nginx -s reload`, чтобы nginx подхватывал продлённые сертификаты.

Для возврата к локальному HTTP восстановите `default-local.conf.bak`. Не включайте HSTS до успешной проверки HTTPS.

## 3. Обновление

Перед обновлением сделайте резервную копию БД и проверьте changelog и миграции.

```bash
cd /opt/domovoy-max
git fetch --tags
git checkout <проверенный-тег>
docker compose build
docker compose exec -T web alembic upgrade head
docker compose up -d
docker compose ps
curl -fsS http://127.0.0.1/health
```

Проверьте логи web, фоновые задачи и подключённых ботов. Откат приложения выполняйте на предыдущий тег только после оценки совместимости миграций; откат БД восстанавливается из резервной копии на отдельном контуре проверки.

## 4. Резервное копирование

Минимум: ежедневный `pg_dump`, отдельное хранилище и регулярная проверка восстановления.

```bash
mkdir -p /srv/backups/domovoy-max
TS=$(date +%Y%m%d-%H%M)
docker compose -f /opt/domovoy-max/docker-compose.yml \
  exec -T postgres pg_dump -U chatbot -d chatbot_max \
  | gzip > "/srv/backups/domovoy-max/db_$TS.sql.gz"
chmod 600 /srv/backups/domovoy-max/db_*.sql.gz
```

Храните несколько дневных, недельных и месячных копий. Проверяйте восстановление на отдельной БД: наличие файла дампа само по себе не подтверждает восстановимость.

`.env` содержит ключи, без которых зашифрованные токены ботов не восстановить. Храните его отдельно в защищённом менеджере секретов. Не отправляйте `.env` и дампы в git.

## 5. Ротация секретов

| Секрет | Порядок и последствие |
|---|---|
| `JWT_SECRET` | Заменить значение и перезапустить web; текущие сессии будут отозваны. |
| `ADMIN_API_TOKENS` | Удалить отозванный элемент списка и перезапустить web. |
| `POSTGRES_PASSWORD` | Менять согласованно в PostgreSQL и `.env`; порт БД наружу не публиковать. |
| `PLATFORM_FERNET_KEY` | После замены старые токены ботов не расшифровываются. Заранее подготовьте все токены и внесите их повторно через UI. |
| Токен MAX | Перевыпустить у владельца бота и заменить через админку. |
| Пароль администратора | Сменить через UI; при компрометации дополнительно отозвать сессии и проверить audit log. |

## 6. Экспорт и импорт тенанта

Экспорт содержит данные тенанта и должен обрабатываться как конфиденциальный файл.

```bash
docker compose exec -T web python /opt/domovoy-max/deploy/export_tenant.py \
  --dsn "postgresql://$POSTGRES_USER:$POSTGRES_PASSWORD@postgres:5432/$POSTGRES_DB" \
  --tenant-slug <slug> --out /tmp/tenant_<slug>.sql
```

Импорт в новую установку после миграций:

```bash
docker cp tenant_<slug>.sql "$(docker compose ps -q postgres)":/tmp/tenant_<slug>.sql
docker compose exec -T postgres psql -U chatbot -d chatbot_max -f /tmp/tenant_<slug>.sql
```

После переноса на новый контур внесите токены ботов повторно: старый Fernet-ключ на новом контуре не должен использоваться. Проверьте права, состав чатов и отсутствие чужих данных. Удалите временные SQL-файлы после успешной проверки по локальному регламенту.

## 7. Штатные проверки

| Задача | Команда или действие |
|---|---|
| Состояние сервисов | `docker compose ps` |
| Health | `curl -fsS http://127.0.0.1/health` |
| Логи backend | `docker compose logs --since=30m web` |
| Миграции | `docker compose exec -T web alembic upgrade head` |
| Консоль БД | `docker compose exec postgres psql -U chatbot chatbot_max` |
| Demo tenant | `docker compose exec -T web python -m app.scripts.seed_demo` |
| Перезапуск backend | `docker compose restart web` |

Следите за health endpoint, диском, PostgreSQL, Redis, ошибками MAX API и сроками TLS-сертификатов. Доступ к production-серверу и Docker давайте только доверенным администраторам.

## 8. Инцидент с секретом

1. Немедленно отозвать или перевыпустить секрет.
2. Проверить журналы на его использование.
3. Убрать значение из файлов и логов по локальному регламенту.
4. Если значение попало в публичный git, считать его скомпрометированным даже после удаления и переписывания истории.
5. Зафиксировать затронутые системы, время и выполненные действия.

Об уязвимости в открытом коде сообщайте приватно по инструкции `SECURITY.md`.
