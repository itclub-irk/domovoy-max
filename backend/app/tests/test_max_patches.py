"""Патч maxapi: bot_added/bot_removed без user с 10.12.2026.

Проверяем, что события без объекта `user` проходят валидацию
UpdateUnionAdapter (post-10.12 payload), что старый формат с `user` по-
прежнему работает и что get_ids безопасен при отсутствующем user.
"""

from app.services.max_patches import apply_max_patches

apply_max_patches()

import maxapi.types.updates as updates_mod


def _payload(update_type: str) -> dict:
    return {
        "update_type": update_type,
        "timestamp": 1765000000,
        "chat_id": -12345,
        "is_channel": False,
    }


_USER = {
    "user_id": 777,
    "first_name": "Петр",
    "is_bot": False,
    "last_activity_time": 1765000000,
}


def test_bot_added_without_user_validates():
    ev = updates_mod.UpdateUnionAdapter.validate_python(_payload("bot_added"))
    assert isinstance(ev, updates_mod.BotAdded)
    assert ev.user is None
    assert ev.chat_id == -12345
    assert ev.get_ids() == (-12345, None)


def test_bot_removed_without_user_validates():
    ev = updates_mod.UpdateUnionAdapter.validate_python(_payload("bot_removed"))
    assert isinstance(ev, updates_mod.BotRemoved)
    assert ev.user is None
    assert ev.get_ids() == (-12345, None)


def test_events_with_user_still_validate():
    for update_type, cls in (("bot_added", updates_mod.BotAdded), ("bot_removed", updates_mod.BotRemoved)):
        payload = _payload(update_type) | {"user": dict(_USER)}
        ev = updates_mod.UpdateUnionAdapter.validate_python(payload)
        assert isinstance(ev, cls)
        assert ev.user.user_id == 777
        assert ev.user.first_name == "Петр"
        assert ev.get_ids() == (-12345, 777)


def test_patch_is_idempotent():
    # повторный вызов не падает и не ломает схему
    apply_max_patches()
    ev = updates_mod.UpdateUnionAdapter.validate_python(_payload("bot_added"))
    assert isinstance(ev, updates_mod.BotAdded)


def test_other_events_unaffected():
    # message_created должен по-прежнему валидироваться своей схемой
    ev = updates_mod.UpdateUnionAdapter.validate_python(
        {
            "update_type": "message_created",
            "timestamp": 1765000000,
            "message": {
                "body": {"mid": "m1", "seq": 1, "text": "привет"},
                "sender": dict(_USER),
                "recipient": {"chat_id": -12345, "chat_type": "chat"},
                "timestamp": 1765000000,
            },
        }
    )
    assert type(ev).__name__ == "MessageCreated"
