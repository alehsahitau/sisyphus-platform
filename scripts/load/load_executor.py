"""Load-test worker: тот же durable-контур, но с фейковым исполнителем.

Нужен, чтобы мерить систему (lease, claim, PgBouncer, слоты), а не провайдера
LLM. Запускается в prod-like стенде вместо run-worker'а:

    SISYPHUS_RUN_EXECUTION_MODE=worker python scripts/load/load_executor.py

Задержка хода задаётся `LOADTEST_LATENCY_SEC` (по умолчанию 0.2 с).
"""

# ruff: noqa: E402 - sys.path расширяется до импорта src.*

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

ROOT = Path(__file__).resolve().parents[2]
if not (ROOT / 'pyproject.toml').is_file():
    raise SystemExit(f'не найден корень репозитория: {ROOT}')
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.bootstrap import create_bootstrap_container
from src.infrastructure.config.env import load_env_file
from src.infrastructure.logging import setup_logging
from src.infrastructure.runtime import install_stop_handlers, run_compatible

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from typing import Any

    from src.application.shared.dto import RunRequest
    from src.application.shared.ports import ResumeRequest

__all__ = ['FakeExecutor', 'main']

_LATENCY = max(0.0, float(os.getenv('LOADTEST_LATENCY_SEC', '0.2')))


class FakeExecutor:
    """Отдать финальный ответ после задержки, не обращаясь к LLM."""

    async def stream(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        del request
        await asyncio.sleep(_LATENCY)
        yield RuntimeEvent(EventKind.MESSAGE_DELTA, {'text': 'load-'})
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': 'load-ok'})
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})

    async def resume(self, request: ResumeRequest) -> AsyncIterator[RuntimeEvent]:
        del request
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


def _scope_worker(worker: Any, executor: FakeExecutor) -> None:
    """Подменить только исполнитель и ограничить выборку load-пользователями.

    Reconcile отключён: он глобальный и не должен трогать чужие запуски на
    общем стенде. История и memory jobs тоже не пишутся — это профиль очереди.
    """
    if not hasattr(worker, '_executor'):
        raise RuntimeError('RunWorker больше не хранит _executor: load-профиль небезопасен')
    worker._executor = executor
    worker._resumer = executor
    worker._memory_jobs = None
    worker._history = None
    worker._final_reply = lambda *_: None

    async def _candidates(limit: int) -> list[str]:
        candidates = await worker._runs.claimable(
            limit=500,
            max_active_per_user=worker._max_active_runs_per_user,
        )
        selected: list[str] = []
        for run_id in candidates:
            record = await worker._runs.get(run_id)
            if record is not None and record.user_id.startswith('load-user-'):
                selected.append(run_id)
            if len(selected) >= limit:
                break
        return selected

    async def _no_reconcile() -> None:
        return None

    worker._claim_candidates = _candidates
    worker._reconcile_if_due = _no_reconcile


async def _run() -> int:
    container = await create_bootstrap_container()
    handle = container.persistence_handle
    worker = container.run_worker
    if not handle.is_postgres or worker is None:
        print(
            '[ERROR] load-executor требует PostgreSQL и run_worker '
            f'(backend={handle.backend.value}, mode={container.run_execution_mode})',
            file=sys.stderr,
        )
        return 2
    executor = FakeExecutor()
    _scope_worker(worker, executor)
    stop = asyncio.Event()
    install_stop_handlers(asyncio.get_running_loop(), stop)
    try:
        await worker.run_forever(stop)
    finally:
        await container.aclose()
    return 0


def main() -> None:
    """Синхронная точка входа."""
    load_env_file()
    setup_logging()
    raise SystemExit(run_compatible(_run()))


if __name__ == '__main__':
    main()
