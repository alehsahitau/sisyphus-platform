"""Общие примитивы entrypoint'ов: один объект lock-DSN, кодов и unified-флага."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.bootstrap.entrypoints import _common, memory_worker, task_worker, worker

if TYPE_CHECKING:
    import pytest


def test_entrypoints_reexport_shared_entrypoint_contract() -> None:
    """Worker'ы не держат вторые копии кодов выхода, lock-DSN и разбора флага."""
    assert worker.EXIT_UNAVAILABLE is _common.EXIT_UNAVAILABLE
    assert memory_worker.EXIT_UNAVAILABLE is _common.EXIT_UNAVAILABLE
    assert task_worker.EXIT_UNAVAILABLE is _common.EXIT_UNAVAILABLE
    assert worker.EXIT_ALREADY_RUNNING is _common.EXIT_ALREADY_RUNNING
    assert memory_worker.EXIT_ALREADY_RUNNING is _common.EXIT_ALREADY_RUNNING
    assert task_worker.EXIT_ALREADY_RUNNING is _common.EXIT_ALREADY_RUNNING
    assert worker._lock_dsn is _common._lock_dsn
    assert memory_worker._lock_dsn is _common._lock_dsn
    assert task_worker._lock_dsn is _common._lock_dsn
    assert memory_worker._memory_config is _common._memory_config
    assert task_worker._memory_config is _common._memory_config
    assert task_worker.unified_task_worker_enabled is _common.unified_task_worker_enabled


async def test_worker_dispatches_to_unified_mode_through_shared_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    """`worker` использует общий разбор флага, а не повторную проверку env."""
    calls: list[object] = []

    async def _run_task(container: object) -> int:
        calls.append(container)
        return 7

    monkeypatch.setattr(worker, 'unified_task_worker_enabled', lambda: True)
    monkeypatch.setattr(task_worker, 'run_task_worker', _run_task)
    container = object()

    assert await worker.run_worker(container) == 7  # ty: ignore[invalid-argument-type]  # тестовый двойник object
    assert calls == [container]


def test_lock_dsn_prefers_explicit_env_and_falls_back_to_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    """Прямой DSN lock'а читается из env, иначе из conninfo рантайма."""
    monkeypatch.setenv('SISYPHUS_WORKER_LOCK_DSN', ' postgresql://lock.example/db ')
    assert _common._lock_dsn(object()) == 'postgresql://lock.example/db'

    monkeypatch.delenv('SISYPHUS_WORKER_LOCK_DSN')
    runtime = type('_Runtime', (), {'config': type('_Config', (), {'psycopg_conninfo': lambda self: 'dbname=x'})()})()
    assert _common._lock_dsn(runtime) == 'dbname=x'
