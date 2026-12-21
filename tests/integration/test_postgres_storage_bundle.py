"""Storage-bundle: единственная PG-реализация без in-memory-инстансов."""

from __future__ import annotations

from dataclasses import fields
from typing import Any

from src.agent_core.persistence import PersistenceConfig, init_persistence_with_fallback
from src.bootstrap import (
    bootstrap_app_container,
    create_app_container,
    get_app_container,
    reset_app_container,
)
from src.bootstrap.factories.storage import build_postgres_storage
from src.infrastructure.persistence import PostgresRunRepository
from src.ui_reflex.app import _bootstrap_lifespan


def test_postgres_storage_bundle_has_no_inmemory_adapters(
    pg_pool_factory: Any,
    selector_run: Any,
) -> None:
    """Bundle собирается из PG-адаптеров; sweep доступен как callable."""

    async def _scenario() -> tuple[set[str], bool, int]:
        pool = await pg_pool_factory(max_size=2)
        try:
            storage = build_postgres_storage(pool)
            adapter_types: set[str] = {type(getattr(storage, item.name)).__name__ for item in fields(storage)}
            removed = await storage.deleted_user_sweep() if storage.deleted_user_sweep is not None else -1
            return adapter_types, storage.account_data.durable, removed
        finally:
            await pool.close()

    adapter_types, durable, removed = selector_run(_scenario())

    assert not {name for name in adapter_types if name.startswith('InMemory')}
    assert durable is True
    assert removed >= 0


def test_container_uses_prebuilt_storage_without_rebinding(
    test_dsn: str,
    selector_run: Any,
    monkeypatch: Any,
) -> None:
    """Новый путь собирает контейнер на PG и не переключает адаптеры повторно."""
    monkeypatch.setenv('DATABASE_URL', test_dsn)

    async def _scenario() -> tuple[bool, bool, bool, bool, bool, str, bool, bool]:
        reset_app_container()
        handle = await init_persistence_with_fallback(config=PersistenceConfig.load(dsn=test_dsn))
        assert handle.postgres_runtime is not None
        container = create_app_container(
            persistence=handle,
            storage=build_postgres_storage(handle.postgres_runtime.pool),
        )
        try:
            adapter_before = container.memory_store
            proposals_before = container.proposals
            await container.ensure_runtime_ready(
                check_llm_provider=False,
                run_startup_maintenance=False,
            )
            memory_store: Any = container.memory_store
            return (
                container.persistence_handle is handle,
                container.memory_store is adapter_before,
                container.proposals is proposals_before,
                isinstance(container.run_repository, PostgresRunRepository),
                container.storage_backend == 'postgres',
                container.run_execution_mode,
                container.run_worker is not None,
                memory_store._purge is not None,
            )
        finally:
            await container.aclose()
            reset_app_container()

    (
        same_handle,
        adapter_unchanged,
        proposals_unchanged,
        run_is_postgres,
        store_is_postgres,
        execution_mode,
        has_worker,
        store_purge_ready,
    ) = selector_run(_scenario())

    assert same_handle is True
    assert adapter_unchanged is True
    assert proposals_unchanged is True
    assert run_is_postgres is True
    assert store_is_postgres is True
    assert execution_mode == 'worker'
    assert has_worker is True
    assert store_purge_ready is True


def test_bootstrap_app_container_is_singleton(
    test_dsn: str,
    selector_run: Any,
    monkeypatch: Any,
) -> None:
    """Startup-хук UI собирает контейнер один раз и не открывает второй пул."""
    monkeypatch.setenv('DATABASE_URL', test_dsn)

    async def _scenario() -> tuple[bool, bool]:
        reset_app_container()
        first = await bootstrap_app_container()
        second = await bootstrap_app_container()
        try:
            return first is second, first.persistence_handle.is_postgres
        finally:
            await first.aclose()
            reset_app_container()

    same_instance, is_postgres = selector_run(_scenario())

    assert same_instance is True
    assert is_postgres is True


def test_ui_bootstrap_lifespan_ready_before_first_yield(
    test_dsn: str,
    selector_run: Any,
    monkeypatch: Any,
) -> None:
    """Контекстный lifespan ждёт PG-контейнер до входа, а не планирует задачу."""
    monkeypatch.setenv('DATABASE_URL', test_dsn)

    async def _scenario() -> bool:
        reset_app_container()
        try:
            async with _bootstrap_lifespan():
                container = get_app_container()
                return container.persistence_handle.is_postgres
        finally:
            container = get_app_container()
            await container.aclose()
            reset_app_container()

    ready_before_entry = selector_run(_scenario())

    assert ready_before_entry is True
