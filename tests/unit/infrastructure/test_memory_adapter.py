"""Адаптер Store: пользовательские данные не зеркалируются, остаётся очистка legacy-копии."""

from __future__ import annotations

from typing import Any

import pytest
from langgraph.store.memory import InMemoryStore

from src.infrastructure.persistence import DeclarativeMemoryStoreAdapter


class _FakeStore:
    """Store-двойник: запоминает `adelete` и умеет падать по требованию."""

    def __init__(self, *, failure: Exception | None = None) -> None:
        self._store = InMemoryStore()
        self.failure = failure
        self.deleted: list[tuple[Any, str]] = []

    async def adelete(self, namespace: Any, key: str) -> None:
        self.deleted.append((namespace, key))
        if self.failure is not None:
            raise self.failure
        await self._store.adelete(namespace, key)


def test_adapter_has_only_legacy_delete_path() -> None:
    """У адаптера нет методов записи/чтения пользовательских данных в Store."""
    adapter = DeclarativeMemoryStoreAdapter(InMemoryStore())
    public = {name for name in dir(adapter) if not name.startswith('_')}

    assert public == {'delete_user_legacy_memory'}


async def test_delete_removes_legacy_profile_key() -> None:
    """Legacy-копия прежних версий удаляется по пространству профиля."""
    store = _FakeStore()
    adapter = DeclarativeMemoryStoreAdapter(store)  # ty: ignore[invalid-argument-type]  # тестовый двойник BaseStore

    await adapter.delete_user_legacy_memory(user_id='usr_1')

    assert store.deleted == [(('usr_1', 'profile'), 'AGENTS.md')]


async def test_delete_failure_is_not_swallowed() -> None:
    """Сбой удаления legacy-копии виден сценарию, а не маскируется успехом."""
    adapter = DeclarativeMemoryStoreAdapter(_FakeStore(failure=RuntimeError('store down')))  # ty: ignore[invalid-argument-type]  # тестовый двойник BaseStore

    with pytest.raises(RuntimeError, match='legacy-копию'):
        await adapter.delete_user_legacy_memory(user_id='usr_1')
