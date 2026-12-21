"""Тесты идемпотентного журнала операций (`WriteOperationRunner`)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tests.support.storage import InMemoryWriteOperationJournal

from src.application.errors import InvalidCommandError
from src.application.shared.operations import WriteOperationRunner, payload_hash


async def _runner() -> tuple[WriteOperationRunner, InMemoryWriteOperationJournal, list[int]]:
    """Собрать runner и счётчик фактических выполнений."""
    journal = InMemoryWriteOperationJournal()
    calls: list[int] = []

    async def _action() -> dict[str, Any]:
        calls.append(1)
        return {'status': 'ok', 'data': {'value': len(calls)}}

    runner = WriteOperationRunner(journal=journal, clock=lambda: datetime(2026, 10, 28, tzinfo=UTC))
    return runner, journal, calls


async def test_committed_operation_is_not_repeated() -> None:
    """Повтор с тем же payload возвращает сохранённый результат без side effect."""
    runner, _journal, calls = await _runner()

    async def _action() -> dict[str, Any]:
        calls.append(1)
        return {'status': 'ok', 'data': {'value': len(calls)}}

    first = await runner.run(run_id='run-1', tool_name='patch', payload={'a': 1}, action=_action)
    second = await runner.run(run_id='run-1', tool_name='patch', payload={'a': 1}, action=_action)

    assert first == second
    assert len(calls) == 1


async def test_pending_operation_without_retry_returns_busy() -> None:
    """`pending` без явного разрешения не повторяется: исход неизвестен."""
    runner, journal, calls = await _runner()

    async def _action() -> dict[str, Any]:
        calls.append(1)
        return {'status': 'ok'}

    await journal.begin(
        operation_id='run-1:patch:abc',
        run_id='run-1',
        tool_name='patch',
        payload_hash=payload_hash({'a': 1}),
        request={'a': 1},
        now=datetime(2026, 10, 28, tzinfo=UTC),
    )
    result = await runner.run(
        run_id='run-1',
        tool_name='patch',
        payload={'a': 1},
        action=_action,
        operation_id='run-1:patch:abc',
    )

    assert result['status'] == 'error'
    assert result['error_code'] == 'operation_in_progress'
    assert calls == []


async def test_failure_is_recorded_and_retryable() -> None:
    """Ошибка фиксируется в журнале; повтор после `failed` разрешён."""
    runner, _journal, _calls = await _runner()
    attempts = {'count': 0}

    async def _failing() -> dict[str, Any]:
        attempts['count'] += 1
        raise InvalidCommandError('nope')

    with pytest.raises(InvalidCommandError):
        await runner.run(run_id='run-1', tool_name='patch', payload={'a': 2}, action=_failing)

    async def _ok() -> dict[str, Any]:
        attempts['count'] += 1
        return {'status': 'ok'}

    result = await runner.run(run_id='run-1', tool_name='patch', payload={'a': 2}, action=_ok)
    assert result['status'] == 'ok'
    assert attempts['count'] == 2


async def test_failed_operation_is_not_retried_when_disallowed() -> None:
    """С `allow_retry_failed=False` повтор после failed блокируется."""
    runner, journal, _calls = await _runner()

    async def _failing() -> dict[str, Any]:
        raise InvalidCommandError('nope')

    with pytest.raises(InvalidCommandError):
        await runner.run(
            run_id='run-1',
            tool_name='patch',
            payload={'a': 3},
            action=_failing,
            operation_id='op-3',
        )
    result = await runner.run(
        run_id='run-1',
        tool_name='patch',
        payload={'a': 3},
        action=_failing,
        operation_id='op-3',
        allow_retry_failed=False,
    )
    assert result['status'] == 'error'
    record = await journal.get('op-3')
    assert record is not None
    assert record.status.value == 'failed'
