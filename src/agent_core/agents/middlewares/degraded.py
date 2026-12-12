"""Сигнал деградации harness-а (усечённый ответ из-за предохранителя).

Проблема: `ModelCallLimitMiddleware` при исчерпании лимита завершает граф через
`jump_to='end'`, а `ToolCallLimitMiddleware` блокирует лишние вызовы. Для LangGraph это
**штатное** завершение, поэтому UI получал `completed` и не мог отличить усечённый ответ
от полного.
Решение: middleware помечают причину в `ContextVar`, executor читает её после стрима и
отдаёт `run.terminal{status: degraded}`.

Почему хранится **мутабельный объект**, а не строка
----------------------------------------------------
LangSmith-инструментация LangChain оборачивает вызовы модели и инструментов в
`asyncio.create_task`. Дочерняя задача получает **копию** контекста: если внутри неё
сделать `ContextVar.set(...)`, запись не вернётся в задачу-владельца запуска, и executor
увидит `None`. Поэтому `ContextVar` хранит один объект состояния, а `mark_degraded`
мутирует его поле: копия контекста копирует ссылку, и изменение видно всем задачам
запуска. `reset_degraded()` создаёт новый объект, изолируя параллельные запуски.

Причина **первая побеждает**: `stuck_loop` не перетирается последующим
`budget_finalize`, иначе корневая причина теряется.
"""

from __future__ import annotations

from contextvars import ContextVar

from src.infrastructure.logging import get_logger

__all__ = ['consume_degraded_reason', 'degraded_reason', 'mark_degraded', 'reset_degraded']

_log = get_logger(__name__)


class _DegradedState:
    """Мутабельная ячейка причины деградации, общая для копий контекста запуска."""

    __slots__ = ('reason',)

    def __init__(self) -> None:
        """Создать пустую ячейку."""
        self.reason: str | None = None


#: Ячейка причины текущего запуска (`model_call_limit`, `stuck_loop`, ...).
_DEGRADED_STATE: ContextVar[_DegradedState | None] = ContextVar('harness_degraded_state', default=None)


def _state() -> _DegradedState:
    """Вернуть ячейку текущего контекста, создав её при первом обращении."""
    state = _DEGRADED_STATE.get()
    if state is None:
        state = _DegradedState()
        _DEGRADED_STATE.set(state)
    return state


def mark_degraded(reason: str) -> None:
    """Пометить текущий запуск как деградировавший (первая причина побеждает).

    Причина не перезаписывается: если run уже деградировал из-за `stuck_loop`,
    последующее исчерпание бюджета не должно маскировать корневую причину.
    Повторная запись той же причины идемпотентна.

    Args:
        reason: Машинная причина (`model_call_limit`, `tool_call_limit`,
            `budget_finalize`, `stuck_loop`, ...).
    """
    state = _state()
    if state.reason is None:
        state.reason = reason
        _log.warning('запуск деградировал', extra={'degraded_reason': reason})
        return
    _log.debug(
        'повторная причина деградации проигнорирована',
        extra={'degraded_reason': reason, 'active_reason': state.reason},
    )


def degraded_reason() -> str | None:
    """Вернуть причину деградации, не сбрасывая её."""
    return _state().reason


def consume_degraded_reason() -> str | None:
    """Вернуть причину деградации и сбросить сигнал (вызывает executor один раз)."""
    state = _state()
    value = state.reason
    state.reason = None
    if value is not None:
        _log.debug('сигнал деградации прочитан исполнителем', extra={'degraded_reason': value})
    return value


def reset_degraded() -> None:
    """Сбросить сигнал перед новым запуском (новая изолированная ячейка)."""
    _DEGRADED_STATE.set(_DegradedState())
