"""Диагностика запуска: владение, выбор последнего запуска и отсутствие текста."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, cast

from src.application.events import EventKind, RunStatus
from src.application.runs.dto import RunEventRecord, RunRecord
from src.application.support.diagnostics import SupportDiagnosticsService

_OWNER = 'usr_owner'
_OTHER = 'usr_other'


class _Runs:
    """Фейковое хранилище запусков: только чтение."""

    def __init__(self, records: list[RunRecord]) -> None:
        self._records = records

    async def get(self, run_id: str) -> RunRecord | None:
        return next((record for record in self._records if record.run_id == run_id), None)

    async def list_for_user(self, *, user_id: str, limit: int = 50) -> tuple[RunRecord, ...]:
        return tuple(record for record in self._records if record.user_id == user_id)[:limit]


class _Events:
    """Фейковый журнал: события по `run_id`."""

    def __init__(self, events: dict[str, list[RunEventRecord]]) -> None:
        self._events = events

    async def list_after(
        self,
        *,
        run_id: str,
        after_seq: int = -1,
        limit: int = 500,
    ) -> list[RunEventRecord]:
        return [event for event in self._events.get(run_id, []) if event.seq > after_seq][:limit]


def _run(run_id: str, *, user_id: str = _OWNER, status: RunStatus = RunStatus.FAILED) -> RunRecord:
    now = datetime(2026, 12, 5, tzinfo=UTC)
    return RunRecord(
        run_id=run_id,
        conversation_id=f'conv-{run_id}',
        thread_id=f'conv-{run_id}',
        user_id=user_id,
        agent_id='assistant',
        status=status,
        provider='ollama',
        model='qwen',
        error_code='provider_unavailable',
        error_message='Провайдер недоступен.',
        created_at=now,
        started_at=now,
        finished_at=now + timedelta(seconds=3),
    )


def _event(run_id: str, seq: int, kind: EventKind, payload: dict[str, object]) -> RunEventRecord:
    return RunEventRecord(run_id=run_id, seq=seq, event_id=f'{run_id}-{seq}', kind=kind, payload=dict(payload))


def _service(records: list[RunRecord], events: dict[str, list[RunEventRecord]]) -> SupportDiagnosticsService:
    return SupportDiagnosticsService(runs=cast('Any', _Runs(records)), events=cast('Any', _Events(events)))


async def test_owner_reads_own_run_summary() -> None:
    """Владелец получает статус, коды инструментов и длительность."""
    # Arrange.
    record = _run('run-a')
    service = _service(
        [record],
        {
            'run-a': [
                _event('run-a', 0, EventKind.TOOL_START, {'tool': 'search_product_docs'}),
                _event('run-a', 1, EventKind.TOOL_ERROR, {'tool': 'search_product_docs', 'error_code': 'internal'}),
                _event('run-a', 2, EventKind.RUN_TERMINAL, {'status': 'failed', 'degraded_reason': 'provider'}),
            ]
        },
    )

    # Act.
    summary = await service.for_user(user_id=_OWNER, run_id='run-a')

    # Assert.
    assert summary is not None
    assert summary.status == 'failed'
    assert summary.duration_sec == 3.0
    assert summary.tool_starts == {'search_product_docs': 1}
    assert summary.tool_errors == {'internal': 1}
    assert summary.degraded_reason == 'provider'


async def test_other_user_gets_nothing_for_foreign_run() -> None:
    """Чужой запуск неотличим от отсутствующего."""
    service = _service([_run('run-a')], {})

    assert await service.for_user(user_id=_OTHER, run_id='run-a') is None
    assert await service.for_user(user_id=_OTHER, run_id='missing') is None


async def test_default_selection_skips_current_and_prefers_failed() -> None:
    """Без `run_id` берётся последний неуспешный запуск, кроме текущего support-run."""
    # Arrange: более свежий успешный, текущий support и старый failed.
    service = _service(
        [
            _run('run-new', status=RunStatus.COMPLETED),
            _run('run-support', status=RunStatus.RUNNING),
            _run('run-failed', status=RunStatus.DEGRADED),
        ],
        {},
    )

    # Act.
    summary = await service.for_user(user_id=_OWNER, current_run_id='run-support')

    # Assert.
    assert summary is not None
    assert summary.run_id == 'run-failed'
    assert [item['run_id'] for item in summary.recent_runs] == ['run-new', 'run-failed']


async def test_terminal_final_text_never_leaks() -> None:
    """`run.terminal` содержит текст ответа, но сводка его не копирует."""
    service = _service(
        [_run('run-a')],
        {
            'run-a': [
                _event(
                    'run-a',
                    0,
                    EventKind.RUN_TERMINAL,
                    {'status': 'failed', 'final_text': 'SECRET USER TEXT', 'error': {'code': 'internal'}},
                )
            ]
        },
    )

    summary = await service.for_user(user_id=_OWNER, run_id='run-a')

    assert summary is not None
    assert 'SECRET USER TEXT' not in str(summary.as_payload())
    assert summary.error_code == 'provider_unavailable'
