"""Async engine и фабрика сессий.

Использование в FastAPI: через зависимость `get_session()` (см. utils).
В скриптах/seed: `async with AsyncSessionLocal() as s`.
"""

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import settings

engine = create_async_engine(
    settings.database_url,
    echo=False,
    pool_pre_ping=True,
)

AsyncSessionLocal = async_sessionmaker[AsyncSession](
    bind=engine,
    expire_on_commit=False,
    class_=AsyncSession,
)
