"""In-memory вход запуска неизменяем по prompt; refs секретов не содержат значений."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from src.application.errors import IdempotencyConflictError, InvalidCommandError
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunRecord
from src.application.secrets.dto import RunSecretRef
from src.domain.secrets_vault import SecretScope
from tests.support.storage import (
    InMemoryRunEventStore,
    InMemoryRunRepository,
)

_NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)


def _ref(secret_id: str = 'secret-1', binding_key: str = 'mcp.srv-1') -> RunSecretRef:  # noqa: S107
    """Непрозрачная ссылка Secret Vault без значения."""
    return RunSecretRef(secret_id=secret_id, scope=SecretScope.USER_MCP, binding_key=binding_key)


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


async def test_repeated_input_keeps_the_first_prompt_and_refs() -> None:
    """Повторный `save_input` сообщает `False` и не меняет сохранённый вход."""
    coordinator, _runs = _coordinator()
    run_id = await _accepted(coordinator)

    first = await coordinator.save_input(
        run_id=run_id,
        prompt='первый ход',
        secret_refs=(_ref('secret-1'),),
    )
    second = await coordinator.save_input(
        run_id=run_id,
        prompt='второй ход',
        secret_refs=(_ref('secret-2'),),
    )

    assert first is True
    assert second is False
    assert await coordinator.input_for(run_id) == 'первый ход'
    assert await coordinator.secret_refs_for(run_id) == (_ref('secret-1'),)


async def test_refs_fill_while_run_is_still_accepted() -> None:
    """Ссылки можно дозаполнить до claim, не перезаписывая ход."""
    coordinator, _runs = _coordinator()
    run_id = await _accepted(coordinator)
    await coordinator.save_input(run_id=run_id, prompt='ход')

    saved = await coordinator.save_input(
        run_id=run_id,
        prompt='другой ход',
        secret_refs=(_ref('secret-late'),),
    )

    assert saved is False
    assert await coordinator.input_for(run_id) == 'ход'
    assert await coordinator.secret_refs_for(run_id) == (_ref('secret-late'),)


async def test_secret_refs_are_snapshot_of_accepted_run() -> None:
    """Ссылки, переданные при accept, — снимок запуска; повтор его не переписывает."""
    coordinator, _runs = _coordinator()
    run_id = await _accepted(coordinator)
    await coordinator.save_input(
        run_id=run_id,
        prompt='Разбери задачу',
        secret_refs=(_ref('secret-v1'),),
    )

    resent = await coordinator.save_input(
        run_id=run_id,
        prompt='Разбери задачу',
        secret_refs=(_ref('secret-v2'),),
    )
    assert resent is False

    claimed = await coordinator.claim(run_id, worker_id='worker-a')

    assert claimed is not None
    assert await coordinator.secret_refs_for(run_id) == (_ref('secret-v1'),)


async def test_late_refs_are_not_added_after_claim() -> None:
    """Поздняя доставка не дописывает ссылки к уже идущему запуску."""
    coordinator, _runs = _coordinator()
    run_id = await _accepted(coordinator)
    await coordinator.save_input(run_id=run_id, prompt='ход', secret_refs=(_ref('secret-1'),))
    await coordinator.claim(run_id, worker_id='worker-a')

    await coordinator.save_input(run_id=run_id, prompt='ход', secret_refs=(_ref('secret-2'),))

    assert await coordinator.secret_refs_for(run_id) == (_ref('secret-1'),)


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
        secret_refs=(_ref('secret-first'),),
        fingerprint='fp-1',
    )

    assert created is True
    assert await runs.get_input(record.run_id) == 'первый ход'
    assert await runs.get_input_secret_refs(record.run_id) == (_ref('secret-first'),)


async def test_repeat_with_same_fingerprint_returns_existing_input() -> None:
    """Повтор того же ключа и fingerprint не создаёт второй запуск и не меняет prompt."""
    _coordinator_instance, runs = _coordinator()
    first, _ = await runs.accept_with_input(run=_record(), prompt='первый ход', fingerprint='fp-1')

    second, created = await runs.accept_with_input(
        run=_record(run_id='run-2'),
        prompt='второй ход',
        secret_refs=(_ref('secret-late'),),
        fingerprint='fp-1',
    )

    assert created is False
    assert second.run_id == first.run_id
    assert await runs.get_input(first.run_id) == 'первый ход'
    assert await runs.get_input_secret_refs(first.run_id) == (_ref('secret-late'),)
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
