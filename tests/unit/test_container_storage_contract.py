"""Контракт сборки контейнера: storage и persistence обязательны."""

from __future__ import annotations

from typing import Any

import pytest

from src.agent_core.persistence import PersistenceConfig, PersistenceUnavailableError
from src.bootstrap import create_app_container, get_app_container, reset_app_container
from src.bootstrap.factories.storage import bootstrap_persistence


def test_container_requires_persistence_and_storage() -> None:
    """Без аргументов фабрика не строит скрытый memory-контейнер."""
    reset_app_container()

    with pytest.raises(ValueError, match='обязательны'):
        create_app_container()


def test_persistence_and_storage_are_passed_together() -> None:
    """Один из аргументов без второго — ошибка конфигурации композиции."""
    reset_app_container()
    fake: Any = object()

    with pytest.raises(ValueError, match='обязательны'):
        create_app_container(persistence=fake)
    with pytest.raises(ValueError, match='обязательны'):
        create_app_container(storage=fake)


async def test_bootstrap_persistence_rejects_memory_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Entrypoints не стартуют на memory-fallback: handle закрывается, ошибка явная.

    Ambient `DATABASE_URL` из CI-окружения или локального `environment/.env.local`
    иначе даёт попытку подключения к PostgreSQL с сетевым таймаутом, и исход
    зависел бы от хоста, а не от кода.
    """
    monkeypatch.setenv('APP_ENV', 'test')
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('PERSISTENCE_DSN', raising=False)
    monkeypatch.setattr(PersistenceConfig, 'env_files', ())

    with pytest.raises(PersistenceUnavailableError, match='durable bootstrap'):
        await bootstrap_persistence(PersistenceConfig(dsn=None))


def test_get_app_container_requires_bootstrap() -> None:
    """Без bootstrap getter не создаёт memory-контейнер."""
    reset_app_container()

    with pytest.raises(RuntimeError, match='не инициализирован'):
        get_app_container()
