FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        libpq-dev \
        curl \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 app \
    && useradd --system --uid 10001 --gid app --no-create-home \
        --shell /usr/sbin/nologin app

# Сертификаты НУЦ Минцифры (Russian Trusted Root CA + Sub CA SSL RSA 2024).
# Нужны для TLS-доступа к platform-api2.max.ru — новый хост MAX Bot API подписан
# этими CA, которых нет в стоковом bundle (миграция MAX, дедлайн 2026-07-19).
# Сервер промежуточный сертификат в handshake не отдаёт, поэтому в store кладём оба.
COPY certs/russian_trusted_root_ca.crt certs/russian_trusted_sub_ca_2024.crt \
     /usr/local/share/ca-certificates/
RUN update-ca-certificates

COPY requirements.txt .
RUN python -m pip install --upgrade "pip>=26.2,<27" "setuptools>=84.1,<85" \
    && pip install -r requirements.txt

COPY app/ ./app/
COPY alembic/ ./alembic/
COPY alembic.ini ./alembic.ini

# Приложение не пишет в ФС (логи — stdout, PYTHONDONTWRITEBYTECODE=1),
# поэтому read-only /app для non-root пользователя достаточен.
RUN chown -R app:app /app

USER app

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*"]
