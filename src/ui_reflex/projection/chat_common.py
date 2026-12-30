"""Константы, каталоги подписей и общий логгер проекции чата.

Вынесены из редуктора `chat`, чтобы проекция, форматирование строк и
activity-mixin делили один источник статусов, лимитов и ключей i18n.
"""

from __future__ import annotations

import logging
from typing import Any

from src.application.events import TERMINAL_RUN_STATUSES, EventKind, RunStatus
from src.application.i18n import resolve

__all__ = [
    'ACTIVITY_LIMIT',
    'MAX_CARD_TEXT',
    'STOP_STATUSES',
    'ReducerLogger',
]

#: Причина деградации → ключ каталога (машинные коды не показываем).
_DEGRADED_REASON_KEYS: dict[str, str] = {
    'budget_finalize': 'chat.degraded.budget_finalize',
    'model_call_limit': 'chat.degraded.model_call_limit',
    'tool_call_limit': 'chat.degraded.tool_call_limit',
    'stuck_loop': 'chat.degraded.stuck_loop',
    'token_budget': 'chat.degraded.token_budget',
    'time_budget': 'chat.degraded.time_budget',
    'cost_budget': 'chat.degraded.cost_budget',
    'history_write_failed': 'chat.degraded.history_write_failed',
    'required_tool_unavailable': 'chat.degraded.required_tool_unavailable',
    'rubric_grader_error': 'chat.degraded.rubric_grader_error',
    'rubric_max_iterations': 'chat.degraded.rubric_max_iterations',
    'unconfirmed_write': 'chat.degraded.unconfirmed_write',
    'tool_error': 'chat.degraded.tool_error',
    'step_budget': 'chat.degraded.step_budget',
    'subagent_step_budget': 'chat.degraded.subagent_step_budget',
}
_DEGRADED_DEFAULT_KEY = 'chat.degraded.default'


#: Статусы, после которых polling прекращается (`awaiting_decision` — пауза).
#: Терминальный набор берётся у прикладного каталога, чтобы UI не расходился с ним.
STOP_STATUSES: frozenset[str] = frozenset(status.value for status in TERMINAL_RUN_STATUSES) | frozenset(
    {RunStatus.AWAITING_DECISION.value}
)


#: Инструменты с собственной подписью; остальные получают `generic`.
_TOOL_NAMES: frozenset[str] = frozenset(
    {
        'fetch_public_document',
        'read_document',
        'search_public_web',
        'search_memory',
        'propose_memory_note',
    }
)

#: Префикс ключей подписи инструмента: `chat.tool.<name>.<stage>`.
_TOOL_KEY_PREFIX = {name: f'chat.tool.{name}' for name in _TOOL_NAMES}
_GENERIC_KEY_PREFIX = 'chat.tool.generic'
_MCP_KEY_PREFIX = 'chat.tool.mcp'

#: Вызов субагента: отдельная формулировка, чтобы не путать с инструментом.
_DELEGATION_TOOL = 'task'
_DELEGATION_KEY_PREFIX = 'chat.tool.delegation'

#: Причина сбоя → ключ каталога для интерфейса.
_ERROR_KEYS: dict[str, str] = {
    'source_unavailable': 'chat.tool_error.source_unavailable',
    'timeout': 'chat.tool_error.timeout',
    'rate_limited': 'chat.tool_error.rate_limited',
    'not_found': 'chat.tool_error.not_found',
    'access_denied': 'chat.tool_error.access_denied',
    'auth_required': 'chat.tool_error.auth_required',
    'unsupported_format': 'chat.tool_error.unsupported_format',
    'version_conflict': 'chat.tool_error.version_conflict',
    'invalid_input': 'chat.tool_error.invalid_input',
    'unknown_outcome': 'chat.tool_error.unknown_outcome',
    'limit_reached': 'chat.tool_error.limit_reached',
    'internal': 'chat.tool_error.internal',
    'loop_detected': 'chat.tool_error.loop_detected',
    'screening_blocked': 'chat.tool_error.screening_blocked',
}
_ERROR_DEFAULT_KEY = 'chat.tool_error.default'

#: Сколько строк действия держим в чате; остальное уходит в историю запуска.
#: Публичное имя: capabilities и view берут лимит у владельца значения.
ACTIVITY_LIMIT = 3

#: Известные коды провенанса: неизвестный код не даёт ложного «На основе».
_KNOWN_AFFECTS: frozenset[str] = frozenset(
    {
        'public_page',
        'web_search',
        'memory',
        'shell_execution',
        'support_issue',
        'external_service',
    }
)

#: Виды элементов плоской ленты: сообщение, группа шагов, квитанция HITL,
#: компактный терминальный статус хода без ответа и живая сводка запуска.
_TIMELINE_MESSAGE = 'message'
_TIMELINE_STEPS = 'steps'
_TIMELINE_RECEIPT = 'receipt'
_TIMELINE_STATUS = 'status'
_TIMELINE_LIVE = 'live'

#: Статусы активного запуска, при которых показывается живая сводка без шагов.
_LIVE_STATUSES: frozenset[str] = frozenset({RunStatus.ACCEPTED.value, RunStatus.RUNNING.value})

#: Исходы хода, которые обязаны оставить след под репликой пользователя:
#: иначе в ленте остаются подряд идущие вопросы без причины и ответа.
_OUTCOME_STATUSES: frozenset[str] = frozenset(
    {RunStatus.CANCELLED.value, RunStatus.FAILED.value, RunStatus.INTERRUPTED.value}
)
_OUTCOME_LABEL_KEYS: dict[str, str] = {
    RunStatus.CANCELLED.value: 'chat.timeline.cancelled',
    RunStatus.FAILED.value: 'chat.timeline.failed',
    RunStatus.INTERRUPTED.value: 'chat.timeline.interrupted',
}

#: События журнала, из которых собирается след шагов одного запуска.
#: `delegation.interrupt` сюда не входит: он не публикуется в `app.run_events`.
_ACTIVITY_EVENTS: frozenset[EventKind] = frozenset(
    {
        EventKind.TOOL_START,
        EventKind.TOOL_RESULT,
        EventKind.TOOL_ERROR,
        EventKind.TOOL_DETAIL,
        EventKind.DELEGATION_START,
        EventKind.DELEGATION_DELTA,
        EventKind.DELEGATION_REASONING,
        EventKind.DELEGATION_STATUS,
        EventKind.DELEGATION_RESULT,
        EventKind.REASONING_DELTA,
    }
)

#: Границы округления длительности: быстрее — «<0,1 с», дольше — целые секунды.
_FAST_MS = 100
_TEN_SECONDS_MS = 10_000

#: Статусы строки действия.
_ROW_RUNNING = 'running'
_ROW_OK = 'ok'
_ROW_EMPTY = 'empty'
_ROW_ERROR = 'error'
_ROW_CANCELLED = 'cancelled'
_ROW_UNKNOWN = 'unknown'
_ROW_WAIT = 'wait'

#: Статус карточки субагента → (статус строки, ключ подписи бейджа).
_CARD_STATUSES: dict[str, tuple[str, str]] = {
    'running': (_ROW_RUNNING, 'chat.activity.card_status.running'),
    'waiting': (_ROW_WAIT, 'chat.activity.card_status.waiting'),
    'complete': (_ROW_OK, 'chat.activity.card_status.complete'),
    'error': (_ROW_ERROR, 'chat.activity.card_status.error'),
    'cancelled': (_ROW_CANCELLED, 'chat.activity.card_status.cancelled'),
}

#: Итог `delegation.result` → статус карточки (пустой результат — не сбой).
_CARD_FINAL_STATUSES: dict[str, str] = {
    _ROW_OK: 'complete',
    _ROW_EMPTY: 'complete',
    _ROW_ERROR: 'error',
    _ROW_CANCELLED: 'cancelled',
    _ROW_UNKNOWN: 'error',
}

#: Предел накопленного текста карточки: состояние уходит в браузер целиком,
#: поэтому показываем голову отчёта, а продолжение заменяем маркером усечения.
MAX_CARD_TEXT = 4000


def _t(key: str, locale: str, **values: object) -> str:
    """Подпись каталога с подстановкой плейсхолдеров для серверного текста."""
    return resolve(key, locale, **values)


def _catalog_status(raw: object) -> str:
    """Вернуть статус из `RunStatus` либо пустую строку для неизвестного значения."""
    try:
        return RunStatus(str(raw)).value
    except ValueError:
        return ''


def _card_fields(*, is_subagent: bool, subagent: str, locale: str) -> dict[str, str]:
    """Поля карточки в строке действия; у обычного инструмента они пустые."""
    if not is_subagent:
        return {
            'is_subagent': '0',
            'subagent': '',
            'card_status': '',
            'card_status_label': '',
            'content': '',
            'reasoning': '',
            'reasoning_collapsed': '0',
        }
    return {
        'is_subagent': '1',
        'subagent': subagent[:64],
        'card_status': 'running',
        'card_status_label': _t(_CARD_STATUSES['running'][1], locale),
        'content': '',
        'reasoning': '',
        'reasoning_collapsed': '1',
    }


#: Логгер, который принимает редуктор: stdlib или прикладной адаптер контекста.
ReducerLogger = logging.Logger | logging.LoggerAdapter[Any]
