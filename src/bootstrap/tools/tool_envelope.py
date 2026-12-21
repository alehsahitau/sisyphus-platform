"""Единый ACI-envelope инструментов: успех/ошибка без внутренних деталей."""

from __future__ import annotations

import inspect
from typing import Any, Literal

from src.agent_core.mcp.run_context import current_run_id
from src.application.shared.envelope import build_envelope
from src.infrastructure.logging import get_logger

__all__ = ['fail_envelope', 'ok_envelope', 'status_for_code']

_log = get_logger(__name__)

#: Коды, при которых отказ инструмента важен для эксплуатации, а не только для модели.
_ALERT_CODES = frozenset(
    {'internal', 'unknown_outcome', 'unavailable', 'source_unavailable', 'unauthenticated', 'forbidden'}
)


def status_for_code(code: str) -> Literal['error', 'unavailable', 'denied']:
    """Сопоставить код ошибки классу доступности инструмента."""
    if code in {'unauthenticated', 'forbidden'}:
        return 'denied'
    if code == 'not_found':
        return 'unavailable'
    return 'error'


def ok_envelope(  # noqa: PLR0913 - полный набор полей ACI-envelope
    data: dict[str, Any],
    *,
    provenance: dict[str, Any] | None = None,
    impact: Literal['low', 'medium', 'high'] | None = None,
    alternatives: list[str] | None = None,
    hint: str | None = None,
    warnings: list[str] | None = None,
    truncated: bool = False,
    next_cursor: str | None = None,
    artifact_ref: str | None = None,
    status: Literal['ok', 'degraded'] = 'ok',
    error_code: str | None = None,
) -> dict[str, Any]:
    """Собрать успешный envelope; `degraded` сохраняет данные с причиной ограничения."""
    return build_envelope(
        status=status,
        data=data,
        error_code=error_code,
        impact=impact,
        alternatives=alternatives,
        hint=hint,
        warnings=warnings,
        truncated=truncated,
        next_cursor=next_cursor,
        provenance=provenance,
        artifact_ref=artifact_ref,
    )


def _calling_tool_name() -> str | None:
    """Имя инструмента по ближайшему кадру-вызывающему для контекста отказа.

    Envelope — листовой helper: имя инструмента не приходит параметром, его
    зовут из тела инструмента. Пропускаем собственный модуль и служебные
    helper'ы (имена с `_`), чтобы в лог попал инструмент, а не `_error`.
    """
    frame = inspect.currentframe()
    try:
        caller = frame.f_back if frame is not None else None
        while caller is not None:
            name = caller.f_code.co_name
            if caller.f_globals.get('__name__') != __name__ and not name.startswith('_'):
                return name
            caller = caller.f_back
    finally:
        del frame
    return None


def fail_envelope(
    code: str,
    message: str,
    *,
    retryable: bool = False,
    impact: Literal['low', 'medium', 'high'] | None = None,
    alternatives: list[str] | None = None,
    hint: str | None = None,
    tool_name: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Собрать envelope ошибки.

    `tool_name` и `run_id` попадают в `extra` лога, чтобы отказ инструмента
    можно было сопоставить с конкретным tool и запуском. Если не переданы,
    имя берётся из кадра-вызывающего, а `run_id` — из контекста исполнения
    инструмента (при отсутствии ключ не добавляется).
    """
    status = status_for_code(code)
    context: dict[str, object] = {
        'error_code': code,
        'status': status,
        'retryable': retryable,
    }
    resolved_tool = tool_name or _calling_tool_name()
    if resolved_tool:
        context['tool_name'] = resolved_tool
    resolved_run = run_id or current_run_id()
    if resolved_run:
        context['run_id'] = resolved_run
    if code in _ALERT_CODES:
        _log.warning('инструмент вернул ошибку', extra=context)
    else:
        _log.debug('инструмент вернул отказ', extra=context)
    return build_envelope(
        status=status,
        error_code=code,
        retryable=retryable,
        impact=impact,
        alternatives=alternatives,
        hint=hint,
        message=message,
    )
