"""Адаптер очистки legacy-памяти и реэкспорт хеширования паролей.

In-memory-хранилища перенесены в `tests/support/storage`; здесь остаётся
`DeclarativeMemoryStoreAdapter` поверх LangGraph Store и прежняя точка импорта
для `hash_password`/`verify_password`.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from src.infrastructure.security.passwords import dummy_password_hash, hash_password, verify_password

if TYPE_CHECKING:
    from langgraph.store.base import BaseStore

    from src.application.identity.ports import UserStoreCleanupPort

_log = logging.getLogger(__name__)

__all__ = [
    'DeclarativeMemoryStoreAdapter',
    'dummy_password_hash',
    'hash_password',
    'verify_password',
]


class DeclarativeMemoryStoreAdapter:
    """Реализация `DeclarativeMemoryStorePort` поверх LangGraph `BaseStore`.

    Адаптер удаляет legacy-копию пользовательских данных из Store: новые
    записи туда не пишутся, а `adelete` затрагивает лишь схему `search_path`,
    поэтому нужен `purge` для очистки всех схем LangGraph.
    """

    def __init__(
        self,
        store: BaseStore,
        *,
        purge: UserStoreCleanupPort | None = None,
    ) -> None:
        """Привязать адаптер к store LangGraph.

        Args:
            store: Хранилище, из которого удаляется legacy-копия профиля.
            purge: Очистка Store во всех схемах; без него `adelete` затрагивает
                только схему `search_path`.
        """
        self._store = store
        self._purge = purge

    async def delete_user_legacy_memory(self, *, user_id: str) -> None:
        """Удалить legacy-копию пользовательских данных из Store во всех схемах.

        Raises:
            RuntimeError: Если хотя бы одна схема не подтвердила удаление.
        """
        failures: list[Exception] = []
        try:
            await self._store.adelete((user_id, 'profile'), 'AGENTS.md')
        except Exception as exc:  # noqa: BLE001 - вторая схема всё равно должна быть очищена
            failures.append(exc)
        if self._purge is not None:
            try:
                await self._purge.delete_user_store(user_id=user_id)
            except Exception as exc:  # noqa: BLE001 - обе схемы уже не подтвердили удаление
                failures.append(exc)
        if failures:
            # Молчаливый пропуск оставил бы PII в store и скрыл бы это от сценария.
            _log.error(
                'legacy-копия пользовательских данных из store не удалена',
                extra={'user_id': user_id, 'error_type': type(failures[0]).__name__},
                exc_info=failures[0],
            )
            raise RuntimeError('не удалось удалить legacy-копию пользовательских данных из store') from failures[0]
