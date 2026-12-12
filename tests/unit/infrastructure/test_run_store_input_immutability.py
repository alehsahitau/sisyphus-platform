"""In-memory вход запуска неизменяем по prompt; секреты живут только до claim."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from src.application.errors import IdempotencyConflictError, InvalidCommandError
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunRecord
from tests.support.storage import (
    InMemoryRunEventStore,
    InMemoryRunRepository,
)

_NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)


def _coordinator() -> tuple[RunCoordinator, InMemoryRunRepository]:
    runs = InMemoryRunRepository()
    coordinator = RunCoordinator(runs=runs, events=InMemoryRunEventStore(), clock=lambda: _NOW)
    return coordinator, runs


async def _accepted(coordinator: RunCoordinator) -> str:
    record = await coordinator.accept(
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr_1',
        agent_id='assistant',
    )
    return record.run_id


async def test_repeated_input_keeps_the_first_prompt_and_secrets() -> None:
    """Повторный `save_input` сообщает `False` и не меняет сохранённый вход."""
    coordinator, _runs = _coordinator()
    run_id = await _accepted(coordinator)

    first = await coordinator.save_input(
        run_id=run_id,
        prompt='первый ход',
        secrets={'srv-1': 'token-first'},
    )
    second = await coordinator.save_input(
        run_id=run_id,
        prompt='второй ход',
        secrets={'srv-1': 'token-second'},
    )

    assert first is True
    assert second is False
    assert await coordinator.input_for(run_id) == 'первый ход'
    assert await coordinator.secrets_for(run_id) == {'srv-1': 'token-first'}


async def test_secrets_fill_while_run_is_still_accepted() -> None:
    """Секреты можно дозаполнить до claim, не перезаписывая ход."""
    coordinator, _runs = _coordinator()
    run_id = await _accepted(coordinator)
    await coordinator.save_input(run_id=run_id, prompt='ход')

    saved = await coordinator.save_input(
        run_id=run_id,
        prompt='другой ход',
        secrets={'srv-1': 'token-late'},
    )

    assert saved is False
    assert await coordinator.input_for(run_id) == 'ход'
    assert await coordinator.secrets_for(run_id) == {'srv-1': 'token-late'}


async def test_mcp_key_is_snapshot_of_accepted_run() -> None:
    """Семантика: ключ, переданный при accept, — снимок запуска.

    Смена ключа в UI живёт в private-state сессии и не переписывает уже
    принятый вход. HITL-resume передаёт ключ заново, поэтому обновление на
    возобновлении — отдельная, явная операция.
    """
    coordinator, _runs = _coordinator()
    run_id = await _accepted(coordinator)
    await coordinator.save_input(
        run_id=run_id,
        prompt='Разбери резюме',
        secrets={'srv-1': 'token-v1'},
    )

    # Пользователь сохранил новый ключ в UI и повторно доставил тот же ход.
    resent = await coordinator.save_input(
        run_id=run_id,
        prompt='Разбери резюме',
        secrets={'srv-1': 'token-v2'},
    )
    assert resent is False

    claimed = await coordinator.claim(run_id, worker_id='worker-a')

    assert claimed is not None
    assert await coordinator.secrets_for(run_id) == {'srv-1': 'token-v1'}


async def test_secrets_are_not_restored_after_claim() -> None:
    """Поздняя доставка не воскрешает ключи, очищенные worker'ом после claim."""
    coordinator, _runs = _coordinator()
    run_id = await _accepted(coordinator)
    await coordinator.save_input(run_id=run_id, prompt='ход', secrets={'srv-1': 'token-1'})
    await coordinator.claim(run_id, worker_id='worker-a')
    await coordinator.drop_secrets(run_id)

    await coordinator.save_input(run_id=run_id, prompt='ход', secrets={'srv-1': 'token-2'})

    assert await coordinator.secrets_for(run_id) == {}


async def test_input_for_unknown_run_is_not_persisted() -> None:
    """Вход несуществующего запуска не создаётся (как и в PostgreSQL по внешнему ключу)."""
    _coordinator_instance, runs = _coordinator()

    saved = await runs.save_input(run_id='missing-run', prompt='ход', now=_NOW)

    assert saved is False
    assert await runs.get_input('missing-run') is None


def _record(*, key: str = 'key-1', run_id: str = 'run-1') -> RunRecord:
    """Запуск для атомарного приёма."""
    return RunRecord(
        run_id=run_id,
        conversation_id='conv-atomic',
        thread_id='conv-atomic',
        user_id='usr_1',
        agent_id='assistant',
        idempotency_key=key,
        created_at=_NOW,
        updated_at=_NOW,
    )


async def test_accept_with_input_stores_run_and_input_together() -> None:
    """In-memory приём создаёт запуск и вход одной операцией."""
    _coordinator_instance, runs = _coordinator()

    record, created = await runs.accept_with_input(
        run=_record(),
        prompt='первый ход',
        secrets={'srv-1': 'token-first'},
        fingerprint='fp-1',
    )

    assert created is True
    assert await runs.get_input(record.run_id) == 'первый ход'
    assert await runs.get_input_secrets(record.run_id) == {'srv-1': 'token-first'}


async def test_repeat_with_same_fingerprint_returns_existing_input() -> None:
    """Повтор того же ключа и fingerprint не создаёт второй запуск и не меняет prompt."""
    _coordinator_instance, runs = _coordinator()
    first, _ = await runs.accept_with_input(run=_record(), prompt='первый ход', fingerprint='fp-1')

    second, created = await runs.accept_with_input(
        run=_record(run_id='run-2'),
        prompt='второй ход',
        secrets={'srv-1': 'token-late'},
        fingerprint='fp-1',
    )

    assert created is False
    assert second.run_id == first.run_id
    assert await runs.get_input(first.run_id) == 'первый ход'
    assert await runs.get_input_secrets(first.run_id) == {'srv-1': 'token-late'}
    assert await runs.get('run-2') is None


async def test_same_key_with_different_fingerprint_conflicts() -> None:
    """Другой fingerprint при том же ключе — типизированный конфликт без записи."""
    _coordinator_instance, runs = _coordinator()
    first, _ = await runs.accept_with_input(run=_record(), prompt='первый ход', fingerprint='fp-1')

    with pytest.raises(IdempotencyConflictError):
        await runs.accept_with_input(
            run=_record(run_id='run-2'),
            prompt='второй ход',
            fingerprint='fp-2',
        )

    assert await runs.get_input(first.run_id) == 'первый ход'
    assert await runs.get('run-2') is None


async def test_accept_with_input_rejects_empty_prompt() -> None:
    """Пустой prompt — терминальная валидация, как CHECK в PostgreSQL; run не создаётся."""
    _coordinator_instance, runs = _coordinator()

    with pytest.raises(InvalidCommandError):
        await runs.accept_with_input(run=_record(run_id='run-empty'), prompt='', fingerprint='fp-empty')

    assert await runs.get('run-empty') is None
    assert await runs.get_input('run-empty') is None


async def test_save_input_rejects_empty_prompt() -> None:
    """Пустой prompt не сохраняется и через `save_input` (паритет с CHECK)."""
    coordinator, runs = _coordinator()
    run_id = await _accepted(coordinator)

    with pytest.raises(InvalidCommandError):
        await runs.save_input(run_id=run_id, prompt='', now=_NOW)

    assert await coordinator.input_for(run_id) is None
