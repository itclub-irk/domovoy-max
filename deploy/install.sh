#!/usr/bin/env bash
#
# install.sh — установка Домового Макса на чистую Ubuntu 22.04.
#
# Запускать из корня репозитория (там же лежит docker-compose.yml):
#   sudo bash deploy/install.sh
#
# Что делает:
#   1) ставит Docker Engine + compose-плагин (если нет);
#   2) создаёт /opt/domovoy-max и копирует код;
#   3) генерирует .env из шаблона со свежими секретами;
#   4) собирает и поднимает стек, применяет Alembic-миграции;
#   5) печатает следующие шаги (сертификат, superadmin, токен бота).
#
set -euo pipefail

APP_DIR="/opt/domovoy-max"
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

log(){ printf '\n\033[1;36m== %s ==\033[0m\n' "$*"; }
die(){ printf '\n\033[1;31m!! %s\033[0m\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Запустите от root (sudo bash deploy/install.sh)."

# ── 1. Docker ────────────────────────────────────────────────────────────
if ! command -v docker >/dev/null 2>&1; then
  log "Установка Docker Engine"
  apt-get update
  apt-get install -y ca-certificates curl gnupg
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
    | gpg --dearmor -o /etc/apt/keyrings/docker.gpg
  chmod a+r /etc/apt/keyrings/docker.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] \
    https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get update
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin
fi
docker compose version >/dev/null 2>&1 || die "Нет compose-плагина."

# ── 2. Код ───────────────────────────────────────────────────────────────
log "Копирование кода в $APP_DIR"
mkdir -p "$APP_DIR"
cp -r "$SRC/backend" "$SRC/frontend-app" "$SRC/nginx" "$SRC/deploy" "$SRC/docker-compose.yml" "$APP_DIR/"

# ── 3. .env ──────────────────────────────────────────────────────────────
cd "$APP_DIR"
if [ ! -f .env ]; then
  log "Генерация .env со свежими секретами"
  cp deploy/.env.example .env
  gen_hex(){ openssl rand -hex 32; }
  PG_PASS="$(openssl rand -base64 24 | tr -d '=+/')"
  FERNET="$(docker run --rm python:3.12-slim sh -c \
    'pip -q install cryptography >/dev/null 2>&1 && python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"')"
  sed -i \
    -e "s|POSTGRES_PASSWORD=change_me_strong_password|POSTGRES_PASSWORD=$PG_PASS|" \
    -e "s|WEBHOOK_SECRET=change_me_long_random_string|WEBHOOK_SECRET=$(gen_hex)|" \
    -e "s|PLATFORM_FERNET_KEY=change_me_fernet_key_base64|PLATFORM_FERNET_KEY=$FERNET|" \
    -e "s|JWT_SECRET=change_me_jwt_secret_hex|JWT_SECRET=$(gen_hex)|" \
    -e "s|ADMIN_API_TOKENS=change_me_admin_api_token|ADMIN_API_TOKENS=$(gen_hex)|" \
    .env
  chmod 600 .env
  echo "  .env создан (chmod 600). Заполните SEED_SUPERADMIN_* и PLATFORM_BASE_URL."
else
  echo "  .env уже существует — не трогаем."
fi

# ── 4. Сборка и запуск ───────────────────────────────────────────────────
log "docker compose build"
docker compose build
log "docker compose up -d"
docker compose up -d

log "Alembic-миграции"
docker compose exec -T web alembic upgrade head
docker compose exec -T web python -m app.scripts.seed_demo

# ── 5. Дальнейшие шаги ───────────────────────────────────────────────────
cat <<'EOF'

Установка завершена. Дальше (детали — deploy/RUNBOOK.md):
  1) Домен + первый сертификат: certbot --webroot (webroot примонтирован в nginx).
  2) Заполните SEED_SUPERADMIN_EMAIL/SEED_SUPERADMIN_PASSWORD в .env и перезапустите
     web (docker compose restart web) — superadmin создаётся автоматически на старте,
     после чего переменные можно очистить.
  3) Зайдите в админку по HTTPS, создайте тенант заказчика и добавьте токен бота
     (выдаётся на MAX Partner Platform после верификации юрлица).
  4) Настройте бэкапы: cron pg_dump (см. RUNBOOK, раздел «Бэкапы»).
EOF
