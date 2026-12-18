"""Fail-closed без PostgreSQL: ход не принимается и не исполняется in-process."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from src.application.errors import RunExecutionUnavailableError
from src.application.shared.dto import SubmitTurnCommand
from src.bootstrap import reset_app_container
from src.bootstrap.factories.persistence import resolve_execution_mode
from src.infrastructure.agent_runtime import RegistryRunExecutor
from tests.support.container import build_test_container

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from src.application.events import RuntimeEvent

_AGENT = 'assistant'


def _command() -> SubmitTurnCommand:
    """Команда хода с агентом из штатного реестра."""
    return SubmitTurnCommand(
        user_id='usr_1',
        user_role='user',
        conversation_id='conv-1',
        thread_id='conv-1',
        prompt='Разбери задачу',
        modes={'agent': _AGENT},
    )


async def test_turn_is_rejected_when_storage_is_test_bundle(monkeypatch: Any) -> None:
    """Тестовый bundle — inprocess: приём отклоняется до записи, worker отсутствует."""
    reset_app_container()
    container = build_test_container()
    executor_calls: list[Any] = []

    async def _explode(self: RegistryRunExecutor, request: Any) -> AsyncIterator[RuntimeEvent]:
        """Исполнитель не должен вызываться: in-process путь удалён."""
        del self
        executor_calls.append(request)
        raise AssertionError('исполнитель не должен вызываться')
        yield  # pragma: no cover - недостижимо, нужно для типа асинхронного генератора

    monkeypatch.setattr(RegistryRunExecutor, 'stream', _explode)
    handle = await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)

    assert handle.is_postgres is False
    assert container.run_execution_mode == 'inprocess'
    assert container.run_worker is None
    assert container.run_fallback_reason == 'test_storage'

    status = await container.get_runtime_status_query.execute()

    assert status.fallback_reason == container.run_fallback_reason

    with pytest.raises(RunExecutionUnavailableError, match='PostgreSQL и worker'):
        await container.accept_turn_use_case.execute(_command())

    assert executor_calls == []
    assert await container.run_coordinator.claimable() == []
    await container.aclose()


def test_requested_inprocess_names_mode_as_fallback_reason() -> None:
    """PostgreSQL есть, но запрошен `inprocess`: причина деградации — режим."""
    assert resolve_execution_mode('inprocess', 'postgres') == ('inprocess', 'mode_inprocess')


def test_worker_mode_clears_fallback_reason() -> None:
    """Рабочий режим не несёт причины деградации."""
    assert resolve_execution_mode('worker', 'postgres') == ('worker', None)
    assert resolve_execution_mode('worker', 'memory') == ('inprocess', 'test_storage')
