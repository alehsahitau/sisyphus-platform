"""Восстановление исхода запуска, когда событие `run.terminal` не сохранилось.

Журнал запуска может быть очищен retention'ом, а статус в `app.runs` остаётся.
Пользователь обязан увидеть фактический исход и причину, а не «готово»: причина
в этом случае берётся из записи запуска, а не из payload события.
"""

from __future__ import annotations

from datetime import UTC, datetime

from src.application.events import RunStatus
from src.application.runs.dto import RunRecord, TerminalRun
from src.ui_reflex.chat.state import ChatState

_USER = 'usr_1'
_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)


def _chat() -> ChatState:
    """Экземпляр состояния чата без поднятия подсостояний."""
    # Внутренние флаги Reflex не входят в публичную подпись, но без них
    # создаётся лишняя ветка подсостояний.
    return ChatState(_reflex_internal_init=True, init_substates=False)  # type: ignore[call-arg]


def _run(status: RunStatus, error_message: str | None) -> RunRecord:
    return RunRecord(
        run_id='r-1',
        conversation_id='c1',
        thread_id='c1',
        user_id=_USER,
        agent_id='agent',
        status=status,
        error_message=error_message,
        created_at=_NOW,
    )


def test_failed_without_event_keeps_status_and_shows_record_reason() -> None:
    """Нет события, но есть запись запуска: статус и причина не теряются."""
    # Arrange
    state = _chat()
    terminal = TerminalRun(run=_run(RunStatus.FAILED, 'Сбой провайдера.'), event=None)

    # Act
    state._restore_terminal(terminal)

    # Assert: «готово» вместо сбоя и пустое уведомление были бы потерей исхода.
    assert state.status == RunStatus.FAILED.value
    assert state.notice == 'Сбой провайдера.'
    assert state.notice_kind == 'error'


def test_degraded_without_event_stays_degraded() -> None:
    """Без события деградация не превращается в успех и объясняет себя."""
    # Arrange
    state = _chat()
    terminal = TerminalRun(run=_run(RunStatus.DEGRADED, None), event=None)

    # Act
    state._restore_terminal(terminal)

    # Assert: термальный статус честный, даже когда причина не сохранилась.
    assert state.status == RunStatus.DEGRADED.value
    assert state.notice != ''
