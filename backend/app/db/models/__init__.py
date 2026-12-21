"""ORM-модели.

Чтобы Alembic autogenerate видел все таблицы — этот пакет должен
импортировать каждый модуль с моделями.
"""

from app.db.models import ai  # noqa: F401
from app.db.models import broadcast  # noqa: F401
from app.db.models import core  # noqa: F401
from app.db.models import emergency  # noqa: F401
from app.db.models import moderation  # noqa: F401
from app.db.models import region  # noqa: F401
from app.db.models import stats  # noqa: F401

__all__ = ["ai", "broadcast", "core", "emergency", "moderation", "region", "stats"]
