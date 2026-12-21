"""Восстановление исхода запуска, когда событие `run.terminal` не сохранилось.

Журнал запуска может быть очищен retention'ом, а статус в `app.runs` остаётся.
Пользователь обязан увидеть фактический исход и причину, а не «готово»: причина
в этом случае берётся из машинного кода записи запуска, а не из серверного
русского текста.
"""

from __future__ import annotations

from datetime import UTC, datetime

from src.application.events import RunStatus
from src.application.runs.dto import RunRecord, TerminalRun
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.i18n import CATALOGS

_USER = 'usr_1'
_NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)


def _chat(locale: str = 'ru') -> ChatState:
    """Экземпляр состояния чата без поднятия подсостояний."""
    # Внутренние флаги Reflex не входят в публичную подпись, но без них
    # создаётся лишняя ветка подсостояний.
    state = ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах
    state.locale = locale
    return state


def _run(
    status: RunStatus,
    error_message: str | None = None,
    *,
    error_code: str | None = None,
) -> RunRecord:
    return RunRecord(
        run_id='r-1',
        conversation_id='c1',
        thread_id='c1',
        user_id=_USER,
        agent_id='agent',
        status=status,
        error_code=error_code,
        error_message=error_message,
        created_at=_NOW,
    )


def test_failed_without_event_uses_error_code_instead_of_server_text() -> None:
    """Нет события, но есть код записи: статус и локализованная причина не теряются."""
    # Arrange
    state = _chat('en')
    terminal = TerminalRun(
        run=_run(RunStatus.FAILED, 'Провайдер недоступен.', error_code='provider_unavailable'),
        event=None,
    )

    # Act
    state._restore_terminal(terminal)

    # Assert: серверный текст не показывается, а код даёт подсказку.
    assert state.status == RunStatus.FAILED.value
    assert state.notice == (
        f'{CATALOGS["en"]["errors.provider_unavailable"]} {CATALOGS["en"]["error_hints.provider_unavailable"]}'
    )
    assert 'Провайдер недоступен' not in state.notice
    assert state.notice_kind == 'error'


def test_failed_without_code_hides_legacy_server_text() -> None:
    """Старая запись без кода даёт общее сообщение на языке аккаунта."""
    # Arrange
    state = _chat('en')
    terminal = TerminalRun(run=_run(RunStatus.FAILED, 'Сбой провайдера.'), event=None)

    # Act
    state._restore_terminal(terminal)

    # Assert
    assert state.notice == CATALOGS['en']['errors.internal']
    assert 'Сбой провайдера' not in state.notice
    assert state.notice_kind == 'error'


def test_degraded_without_event_stays_degraded() -> None:
    """Без события деградация не превращается в успех и объясняет себя."""
    # Arrange
    state = _chat()
    terminal = TerminalRun(run=_run(RunStatus.DEGRADED), event=None)

    # Act
    state._restore_terminal(terminal)

    # Assert: термальный статус честный, даже когда причина не сохранилась.
    assert state.status == RunStatus.DEGRADED.value
    assert state.notice != ''
