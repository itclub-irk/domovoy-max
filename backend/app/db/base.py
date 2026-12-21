"""Декларативная база для всех моделей."""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Корень для всех ORM-моделей платформы."""
