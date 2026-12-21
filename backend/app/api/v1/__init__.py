"""REST API v1 — root router.

Все эндпоинты v1 подключаются здесь и монтируются в FastAPI через
`app.api.v1.router`.
"""

from fastapi import APIRouter

from app.api.v1 import (
    ai,
    audit,
    auth,
    bots_chats,
    broadcasts,
    dashboard,
    emergency,
    moderation,
    region,
    settings as settings_api,
    stats,
    tenants,
    unblock,
    users,
)

router = APIRouter(prefix="/api/v1")
router.include_router(auth.router)
router.include_router(dashboard.router)
router.include_router(bots_chats.router)
router.include_router(moderation.router)
router.include_router(emergency.router)
router.include_router(broadcasts.router)
router.include_router(audit.router)
router.include_router(settings_api.router)
router.include_router(unblock.router)
router.include_router(users.router)
router.include_router(tenants.router)
router.include_router(ai.router)
router.include_router(region.router)
router.include_router(stats.router)
