"""Failure-ветки worker'а: maintenance-sweep'ы и метаданные финала не роняют запуск."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from tests.support.storage import InMemoryRunEventStore, InMemoryRunFinalizer, InMemoryRunRepository
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.application.runs import worker_finalize
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.worker import RunWorker
from src.infrastructure.logging import clear_log_context

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    import pytest

    from src.application.runs.dto import RunEventRecord

_USER = 'usr-1'
_AGENT = 'assistant'
_NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)


class _Clock:
    def __call__(self) -> datetime:
        return _NOW


class _Executor:
    def __init__(self, events: list[RuntimeEvent]) -> None:
        self._events = events

    async def stream(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        del request
        for event in self._events:
            yield event


class _Resumer:
    async def resume(self, request: Any) -> AsyncIterator[RuntimeEvent]:
        del request
        if False:  # pragma: no cover - тесты fail-путей не возобновляют HITL
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


class _RecordingHistory:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def record_final_reply(self, **kwargs: Any) -> bool:
        self.calls.append(kwargs)
        return True


class _ReadFailingCoordinator(RunCoordinator):
    """Координатор, у которого чтение журнала падает заданной ошибкой."""

    def __init__(self, *args: Any, events_error: Exception | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._events_error = events_error

    async def events_after(self, run_id: str, *, after_seq: int = -1, limit: int = 500) -> list[RunEventRecord]:
        if self._events_error is not None:
            raise self._events_error
        return await super().events_after(run_id, after_seq=after_seq, limit=limit)

    async def events_by_kind(
        self,
        run_id: str,
        *,
        kind: EventKind,
        after_seq: int = -1,
        limit: int = 500,
    ) -> list[RunEventRecord]:
        if self._events_error is not None:
            raise self._events_error
        return await super().events_by_kind(run_id, kind=kind, after_seq=after_seq, limit=limit)


class _FailingTombstones:
    def __init__(self, error: Exception) -> None:
        self._error = error
        self.calls: list[str] = []

    async def is_user_deleted(self, *, user_id: str) -> bool:
        self.calls.append(user_id)
        raise self._error


class _MaintenanceCoordinator:
    """Минимум координатора для maintenance/reconcile путей."""

    def __init__(
        self,
        *,
        reconcile_error: Exception | None = None,
        stale_inputs_error: Exception | None = None,
    ) -> None:
        self.lease_seconds = 30.0
        self._reconcile_error = reconcile_error
        self._stale_inputs_error = stale_inputs_error
        self.reconcile_calls = 0
        self.stale_input_calls = 0

    async def reconcile_stale(self) -> int:
        self.reconcile_calls += 1
        if self._reconcile_error is not None:
            raise self._reconcile_error
        return 0

    async def delete_stale_inputs(self, *, cutoff: datetime, limit: int) -> int:
        del cutoff, limit
        self.stale_input_calls += 1
        if self._stale_inputs_error is not None:
            raise self._stale_inputs_error
        return 0


def _maintenance_worker(coordinator: _MaintenanceCoordinator, **hooks: Any) -> RunWorker:
    return RunWorker(
        runs=cast('Any', coordinator),
        executor=cast('Any', object()),
        resumer=cast('Any', object()),
        worker_id='worker-a',
        **hooks,
    )


def _completed_events(text: str = 'Готово') -> list[RuntimeEvent]:
    return [
        RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': text}),
        RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value}),
    ]


async def _completed_worker(
    *,
    executor_events: list[RuntimeEvent] | None = None,
    events_error: Exception | None = None,
    tombstones: _FailingTombstones | None = None,
    history: _RecordingHistory | None = None,
) -> tuple[RunWorker, RunCoordinator, InMemoryRunRepository, InMemoryRunEventStore, Any]:
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    coordinator = _ReadFailingCoordinator(
        runs=runs,
        events=events,
        clock=_Clock(),
        finalizer=InMemoryRunFinalizer(runs=runs, events=events),
        events_error=events_error,
    )
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id=_AGENT,
        prompt='Запрос',
    )
    worker = RunWorker(
        runs=coordinator,
        executor=_Executor(executor_events or _completed_events()),
        resumer=cast('Any', _Resumer()),
        worker_id='worker-a',
        history=cast('Any', history),
        tombstones=cast('Any', tombstones),
    )
    return worker, coordinator, runs, events, record


async def test_maintenance_tick_logs_warning_for_each_failed_sweep_and_stays_alive(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Сбой любого sweep'а — WARNING без секретов; остальные sweep'ы всё равно выполняются."""
    marker = 'maintenance-secret owner@example.com'
    calls: list[str] = []

    async def _expire_stale() -> int:
        calls.append('expire_stale')
        raise RuntimeError(marker)

    async def _reconcile_goals() -> int:
        calls.append('reconcile_goals')
        raise RuntimeError(marker)

    async def _sweep_deleted() -> int:
        calls.append('sweep_deleted')
        raise RuntimeError(marker)

    coordinator = _MaintenanceCoordinator(stale_inputs_error=RuntimeError(marker))
    worker = _maintenance_worker(
        coordinator,
        expire_stale=_expire_stale,
        reconcile_goals=_reconcile_goals,
        sweep_deleted=_sweep_deleted,
    )
    caplog.clear()

    # Act: ошибки всех sweep'ов не должны выходить наружу.
    with caplog.at_level(logging.WARNING):
        await worker.maintenance_tick()

    # Assert: каждый sweep попытался выполниться, ошибка каждого стала WARNING.
    assert sorted(calls) == ['expire_stale', 'reconcile_goals', 'sweep_deleted']
    assert coordinator.stale_input_calls == 1
    expected_messages = {
        'очистка proposals не удалась',
        'сверка целей не удалась',
        'sweep удалённых аккаунтов не удался',
        'очистка протухших входов не удалась',
    }
    warnings = [item for item in caplog.records if item.levelno == logging.WARNING]
    observed = {item.getMessage(): item for item in warnings}
    assert expected_messages <= set(observed)
    for message in expected_messages:
        record = observed[message]
        assert record.__dict__.get('error_type') == 'RuntimeError'
        assert record.exc_info is None
        assert marker not in str(record.__dict__)
    assert marker not in caplog.text
    assert 'owner@example.com' not in caplog.text


async def test_periodic_reconcile_failure_warns_and_still_runs_common_sweeps(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Падение `reconcile_stale` логируется WARNING и не отменяет общие sweep'ы."""
    marker = 'reconcile-secret owner@example.com'
    calls: list[str] = []

    async def _expire_stale() -> int:
        calls.append('expire_stale')
        return 0

    coordinator = _MaintenanceCoordinator(reconcile_error=RuntimeError(marker))
    worker = _maintenance_worker(coordinator, expire_stale=_expire_stale)
    worker._last_reconcile = -1e9  # интервал ещё не истёк в fake-времени
    caplog.clear()

    # Act
    with caplog.at_level(logging.WARNING):
        await worker._reconcile_if_due()

    # Assert
    assert coordinator.reconcile_calls == 1
    assert calls == ['expire_stale']
    assert coordinator.stale_input_calls == 1
    warnings = [item for item in caplog.records if item.getMessage() == 'периодический reconcile не удался']
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert warnings[0].__dict__.get('error_type') == 'RuntimeError'
    assert warnings[0].exc_info is None
    assert marker not in caplog.text
    assert 'owner@example.com' not in caplog.text


async def test_citation_parse_failure_keeps_final_answer_and_does_not_leak_error(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Битые citations не отменяют ответ: citations опускаются, текст и статус сохраняются."""
    marker = 'citation-parse-secret owner@example.com'

    def _raise_parse(payload: Any) -> Any:
        del payload
        raise RuntimeError(marker)

    monkeypatch.setattr(worker_finalize, 'citations_from_message_final', _raise_parse)
    history = _RecordingHistory()
    worker, coordinator, _runs, _events, record = await _completed_worker(history=history)
    caplog.clear()

    # Act
    with caplog.at_level(logging.WARNING):
        assert await worker.tick() == 1

    # Assert
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert len(history.calls) == 1
    assert history.calls[0]['payload']['final_text'] == 'Готово'
    assert history.calls[0]['metadata'] == {}
    warnings = [item for item in caplog.records if item.getMessage() == 'citations финального сообщения не разобраны']
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert warnings[0].__dict__.get('run_id') == record.run_id
    assert warnings[0].__dict__.get('error_type') == 'RuntimeError'
    assert warnings[0].exc_info is None
    assert marker not in caplog.text
    assert 'owner@example.com' not in caplog.text


async def test_citation_metadata_failure_keeps_completed_status_and_empty_metadata(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Сбой записи citations в metadata не теряет ответ и финал."""
    marker = 'citation-metadata-secret owner@example.com'

    def _raise_metadata(citations: Any) -> dict[str, object]:
        del citations
        raise RuntimeError(marker)

    monkeypatch.setattr(worker_finalize, 'message_metadata_with_citations', _raise_metadata)
    history = _RecordingHistory()
    worker, coordinator, _runs, _events, record = await _completed_worker(history=history)
    caplog.clear()

    # Act
    with caplog.at_level(logging.WARNING):
        assert await worker.tick() == 1

    # Assert
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert len(history.calls) == 1
    saved = history.calls[0]
    assert saved['payload']['status'] == RunStatus.COMPLETED.value
    assert saved['payload']['final_text'] == 'Готово'
    assert saved['metadata'] == {}
    warnings = [item for item in caplog.records if item.getMessage() == 'citations ответа не записаны в metadata']
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert warnings[0].__dict__.get('run_id') == record.run_id
    assert warnings[0].__dict__.get('error_type') == 'RuntimeError'
    assert warnings[0].exc_info is None
    assert marker not in caplog.text
    assert 'owner@example.com' not in caplog.text


async def test_tombstone_read_failure_does_not_cancel_run_and_masks_pii_in_logs() -> None:
    """Сбой проверки tombstone не отменяет запуск; PII/секрет из ошибки маскируются в JSON-логе."""
    clear_log_context()
    buf, _logger = _capture_json_logs()
    tombstones = _FailingTombstones(RuntimeError('tombstone read failed for owner@example.com token=leak-value'))
    worker, coordinator, _runs, _events, record = await _completed_worker(tombstones=tombstones)

    # Act
    assert await worker.tick() == 1

    # Assert: запуск дошёл до финала, tombstone вызывался, ошибка — ERROR без сырых PII.
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert tombstones.calls == [_USER]
    records = _parse_json_lines(buf)
    errors = [item for item in records if item.get('message') == 'не удалось проверить tombstone удаления аккаунта']
    assert len(errors) == 1
    assert errors[0]['level'] == 'ERROR'
    assert errors[0]['error_type'] == 'RuntimeError'
    assert errors[0]['user_id'] == _USER
    raw = buf.getvalue()
    assert 'owner@example.com' not in raw
    assert 'leak-value' not in raw
    assert '<EMAIL>' in raw
