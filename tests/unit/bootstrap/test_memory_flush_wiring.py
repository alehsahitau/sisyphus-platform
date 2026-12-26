"""Проводка memoryFlush адаптера в composition root (feature-gated)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from src.agent_core.agents.middlewares.memory_flush import MemoryFlushRequest
from src.application.memory_workspace.inbox import MemoryInboxService
from src.infrastructure.agent_runtime.memory_flush import MemoryInboxFlushAdapter
from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from tests.support.container import build_test_container

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Изолировать dotenv/env файловой памяти и кэш конфигов."""
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    monkeypatch.setattr(BaseAppConfig, 'use_profile_env_files', False)
    for name in ('FILE_MEMORY_ENABLED', 'FILE_MEMORY_CURATOR_ENABLED', 'FILE_MEMORY_PRODUCT_MEMORY_ENABLED'):
        monkeypatch.delenv(name, raising=False)
    clear_config_cache()
    yield
    clear_config_cache()


def test_memory_flush_not_wired_when_file_memory_disabled() -> None:
    """При выключенной файловой памяти middleware deps не получают flush-порт."""
    container = build_test_container()

    deps = container.registry.middleware_deps
    assert deps is not None
    assert deps.memory_flush is None
    assert container.memory_inbox_service is None


async def test_memory_flush_adapter_is_wired_and_writes_owner_inbox(monkeypatch: pytest.MonkeyPatch) -> None:
    """Включённая память даёт адаптер, который пишет заметку в реальный inbox контейнера."""
    # Arrange
    monkeypatch.setenv('FILE_MEMORY_ENABLED', 'true')
    container = build_test_container()
    deps = container.registry.middleware_deps
    assert deps is not None
    adapter = deps.memory_flush
    assert isinstance(adapter, MemoryInboxFlushAdapter)
    assert isinstance(container.memory_inbox_service, MemoryInboxService)

    # Act
    accepted = await adapter.flush(
        MemoryFlushRequest(
            user_id='u-memory-flush',
            note='Заметка flush: предпочтение remote',
            run_id='run-flush-1',
            thread_id='thread-1',
        )
    )

    # Assert
    assert accepted is True
    items = await container.memory_inbox_service.list_items('u-memory-flush')
    assert [item.text for item in items] == ['Заметка flush: предпочтение remote']
    assert items[0].source_run_id == 'run-flush-1'
