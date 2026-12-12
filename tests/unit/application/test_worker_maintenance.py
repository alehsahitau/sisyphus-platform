"""Общие maintenance-sweep'ы worker'а: однократность и изоляция ошибок."""

from __future__ import annotations

from typing import Any, cast

from src.application.runs.worker import RunWorker


class _Coordinator:
    """Минимум run-координатора, который трогают maintenance-пути."""

    def __init__(self) -> None:
        self.lease_seconds = 30.0
        self.reconcile_stale_calls = 0
        self.stale_input_calls = 0

    async def reconcile_stale(self) -> int:
        """Периодический reconcile не нужен: тест проверяет только вызов."""
        self.reconcile_stale_calls += 1
        return 0

    async def delete_stale_inputs(self, *, cutoff: Any, limit: int) -> int:
        """Очистка входов считается один раз за maintenance-проход."""
        del cutoff, limit
        self.stale_input_calls += 1
        return 0


def _worker(**hooks: Any) -> tuple[RunWorker, _Coordinator]:
    """Собрать worker с fake-координатором и подменёнными sweep-хуками."""
    coordinator = _Coordinator()
    worker = RunWorker(
        runs=cast('Any', coordinator),
        executor=cast('Any', object()),
        resumer=cast('Any', object()),
        worker_id='worker-a',
        **hooks,
    )
    return worker, coordinator


def _counting_sweeps(calls: list[str]) -> dict[str, Any]:
    """Вернуть хуки, отмечающие вызов и возвращающие нулевой результат."""

    async def _expire_stale() -> int:
        calls.append('expire_stale')
        return 0

    async def _reconcile_goals() -> int:
        calls.append('reconcile_goals')
        return 0

    async def _sweep_deleted() -> int:
        calls.append('sweep_deleted')
        return 0

    return {
        'expire_stale': _expire_stale,
        'reconcile_goals': _reconcile_goals,
        'sweep_deleted': _sweep_deleted,
    }


async def test_maintenance_tick_and_reconcile_run_common_sweeps_once() -> None:
    """Оба пути вызывают общий набор sweep'ов и `delete_stale_inputs` ровно один раз."""
    # Arrange: каждый хук считает свой вызов.
    calls: list[str] = []
    worker, coordinator = _worker(**_counting_sweeps(calls))

    # Act: maintenance-тик.
    await worker.maintenance_tick()

    # Assert: все общие sweep'ы выполнены по одному разу.
    assert sorted(calls) == ['expire_stale', 'reconcile_goals', 'sweep_deleted']
    assert coordinator.stale_input_calls == 1
    assert coordinator.reconcile_stale_calls == 0

    # Act: периодический reconcile.
    calls.clear()
    worker._last_reconcile = 0.0  # интервал ещё не истёк в fake-времени
    await worker._reconcile_if_due()

    # Assert: тот же набор эффектов плюс собственный reconcile запусков.
    assert sorted(calls) == ['expire_stale', 'reconcile_goals', 'sweep_deleted']
    assert coordinator.stale_input_calls == 2
    assert coordinator.reconcile_stale_calls == 1


async def test_sweep_error_does_not_block_other_sweeps() -> None:
    """Сбой одного sweep'а оставляет процесс живым и не отменяет остальные."""
    # Arrange: TTL proposals падает, остальные обязаны выполниться.
    calls: list[str] = []

    async def _expire_stale() -> int:
        calls.append('expire_stale')
        raise RuntimeError('ttl down')

    async def _reconcile_goals() -> int:
        calls.append('reconcile_goals')
        return 2

    async def _sweep_deleted() -> int:
        calls.append('sweep_deleted')
        return 1

    worker, coordinator = _worker(
        expire_stale=_expire_stale,
        reconcile_goals=_reconcile_goals,
        sweep_deleted=_sweep_deleted,
    )

    # Act: maintenance-тик с падающим первым sweep'ом.
    await worker.maintenance_tick()

    # Assert: остальные sweep'ы дошли до выполнения.
    assert sorted(calls) == ['expire_stale', 'reconcile_goals', 'sweep_deleted']
    assert coordinator.stale_input_calls == 1
