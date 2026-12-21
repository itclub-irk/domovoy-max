"""Патч maxapi под изменение MAX API от 2026-12-10.

С 10.12.2026 события `bot_added`/`bot_removed` больше не несут объект `user`
(пользователь, добавивший/удаливший бота). В maxapi (проверено на 1.2.0 и
1.2.4) поле `user` у этих моделей обязательное — без патча такие события не
пройдут валидацию `UpdateUnionAdapter` и будут молча отброшены, а наши
обработчики `bot_added` (авто-регистрация чата, welcome, проверка прав)
перестанут срабатывать. Здесь делаем `user` опциональным и безопасный
`get_ids`.

Когда MAX выпустит официальный фикс maxapi — патч удалить.
"""

from typing import Optional

import structlog

log = structlog.get_logger()

_applied = False


def apply_max_patches() -> None:
    """Делает `user` опциональным у BotAdded/BotRemoved (идемпотентно)."""
    global _applied
    if _applied:
        return

    from pydantic import TypeAdapter

    import maxapi.methods.types.getted_updates as getted_updates_mod
    import maxapi.types.updates as updates_mod
    from maxapi.types.users import User

    def _safe_get_ids(self):
        # user может отсутствовать (post-2026-12-10 payload) — dispatcher
        # дёргает get_ids на каждом событии для FSM-контекста и лога.
        return self.chat_id, getattr(self.user, "user_id", None)

    from pydantic import TypeAdapter
    from pydantic.fields import FieldInfo

    import maxapi.methods.types.getted_updates as getted_updates_mod
    import maxapi.types.updates as updates_mod
    from maxapi.types.users import User

    def _safe_get_ids(self):
        # user может отсутствовать (post-2026-12-10 payload) — dispatcher
        # дёргает get_ids на каждом событии для FSM-контекста и лога.
        return self.chat_id, getattr(self.user, "user_id", None)

    for cls in (updates_mod.BotAdded, updates_mod.BotRemoved):
        cls.__annotations__["user"] = Optional[User]
        # Заменяем FieldInfo: старый держит required=True/default=undefined,
        # model_rebuild сохраняет его поверх новой аннотации.
        cls.model_fields["user"] = FieldInfo(annotation=Optional[User], default=None)
        cls.model_rebuild(force=True)
        cls.get_ids = _safe_get_ids

    # TypeAdapter над дискриминированным union кэширует схемы моделей на
    # момент своего создания — пересобираем и обновляем ссылку, которую
    # getted_updates привязал себе при импорте.
    updates_mod.UpdateUnionAdapter = TypeAdapter(updates_mod.UpdateUnion)
    getted_updates_mod.UpdateUnionAdapter = updates_mod.UpdateUnionAdapter

    _applied = True
    log.info("max.patches.applied", patch="bot_added_removed.optional_user")
