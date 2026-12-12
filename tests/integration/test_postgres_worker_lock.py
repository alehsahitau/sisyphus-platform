"""Advisory lock worker'а на реальном PostgreSQL: эксклюзивность и освобождение."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.infrastructure.persistence.runs.worker_lock import (
    MEMORY_WORKER_LOCK_KEY,
    WORKER_LOCK_KEY,
    single_memory_worker_lock,
    single_worker_lock,
)

if TYPE_CHECKING:
    from collections.abc import Callable


def test_worker_lock_is_exclusive_and_reusable_after_release(
    test_dsn: str,
    selector_run: Callable[[Any], Any],
) -> None:
    """Production-коннектор читает `dict_row`: второй владелец не проходит, после release — проходит."""

    async def _scenario() -> tuple[bool, bool, bool]:
        async with single_worker_lock(test_dsn) as first, single_worker_lock(test_dsn) as second:
            blocked = second
        async with single_worker_lock(test_dsn) as third:
            return first, blocked, third

    first, second, third = selector_run(_scenario())

    assert first is True
    assert second is False
    assert third is True


def test_memory_worker_lock_is_separate_from_run_worker(
    test_dsn: str,
    selector_run: Callable[[Any], Any],
) -> None:
    """Memory-worker держит свой ключ: run-worker не блокируется и наоборот."""
    assert MEMORY_WORKER_LOCK_KEY != WORKER_LOCK_KEY

    async def _scenario() -> tuple[bool, bool, bool, bool]:
        async with (
            single_memory_worker_lock(test_dsn) as memory_first,
            single_memory_worker_lock(test_dsn) as memory_second,
            single_worker_lock(test_dsn) as run_worker,
        ):
            held = (memory_first, memory_second, run_worker)
        async with single_memory_worker_lock(test_dsn) as memory_third:
            return (*held, memory_third)

    memory_first, memory_second, run_worker, memory_third = selector_run(_scenario())

    assert memory_first is True
    assert memory_second is False
    assert run_worker is True
    assert memory_third is True
