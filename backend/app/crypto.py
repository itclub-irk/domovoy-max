"""Шифрование чувствительных строк (токены ботов и т.п.) at-rest.

Используется Fernet (AES-128 + HMAC). Ключ берётся из `settings.platform_fernet_key`.
Сгенерировать новый ключ:

    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

Положить в `.env` как `PLATFORM_FERNET_KEY=<значение>`.
"""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken

from app.config import settings


def _fernet() -> Fernet:
    if not settings.platform_fernet_key:
        raise RuntimeError(
            "PLATFORM_FERNET_KEY is not set. Generate one with "
            "`python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\"` "
            "and put it in .env."
        )
    return Fernet(settings.platform_fernet_key.encode())


def encrypt(plain: str) -> str:
    return _fernet().encrypt(plain.encode()).decode()


def decrypt(token_b64: str) -> str:
    try:
        return _fernet().decrypt(token_b64.encode()).decode()
    except InvalidToken as exc:
        raise RuntimeError("Cannot decrypt: wrong Fernet key or tampered ciphertext") from exc
