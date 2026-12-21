"""Регрессия P0: падение задачи worker-а обязано попадать в лог."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from src.application.runs.worker import RunWorker
from src.infrastructure.logging import clear_log_context
from tests.unit.infrastructure._observability_helpers import _capture_json_logs
from tests.unit.test_observability_regressions import _find, _records


async def test_worker_guarded_task_logs_unexpected_failure() -> None:
    """Падение задачи запуска не должно исчезать в `task.result()`."""
    clear_log_context()
    buf, _ = _capture_json_logs()

    async def _boom(record: Any, *, stop: Any) -> None:
        del record, stop
        raise RuntimeError('boom')

    worker = SimpleNamespace(process=_boom, worker_id='worker-1')
    record = SimpleNamespace(run_id='run-9', attempt=2)

    await RunWorker._process_guarded(worker, record, stop=object())  # ty: ignore[invalid-argument-type]  # тестовый двойник SimpleNamespace

    logged = _find(_records(buf), 'запуск завершился сбоем worker-а')
    assert logged['level'] == 'ERROR'
    assert logged['run_id'] == 'run-9'
    assert logged['attempt'] == 2
    assert logged['error_type'] == 'RuntimeError'
