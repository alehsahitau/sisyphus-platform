"""Worker: спан и лог-контекст охватывают claim и исполнение запуска."""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.runs.dto import RunRecord
from src.application.runs.worker import RunWorker

if TYPE_CHECKING:
    from collections.abc import Generator


class _RecordingTrace:
    """Фабрика контекста, запоминающая аргументы и факт входа."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.entered = 0
        self.exited = 0

    def __call__(self, **kwargs: object) -> contextlib.AbstractContextManager[None]:
        self.calls.append(kwargs)
        trace = self

        @contextlib.contextmanager
        def _scope() -> Generator[None]:
            trace.entered += 1
            try:
                yield
            finally:
                trace.exited += 1

        return _scope()


async def test_process_guarded_binds_run_context() -> None:
    """Исполнение получает спан с run_id, conversation_id, worker_id и attempt."""
    trace = _RecordingTrace()
    worker = object.__new__(RunWorker)
    worker._trace_context = trace
    worker.worker_id = 'worker-1'
    processed: list[str] = []

    async def fake_process(record: RunRecord, *, stop: asyncio.Event) -> None:
        processed.append(record.run_id)

    worker.__dict__['process'] = fake_process
    record = RunRecord(
        run_id='run-1',
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr-1',
        agent_id='assistant',
        attempt=2,
        created_at=datetime.now(UTC),
    )

    await worker._process_guarded(record, stop=asyncio.Event())

    assert processed == ['run-1']
    assert trace.entered == 1
    assert trace.exited == 1
    metadata = trace.calls[0]['metadata']
    assert metadata == {
        'run_id': 'run-1',
        'conversation_id': 'conv-1',
        'worker_id': 'worker-1',
        'attempt': 2,
        'phase': 'execute',
    }
    assert trace.calls[0]['session_id'] == 'conv-1'
    assert trace.calls[0]['user_id'] == 'usr-1'
