"""События вызовов инструментов: allowlist полей и безопасные значения.

Payload `tool.start` / `tool.result` / `tool.error` собирается только здесь.
Аргументы вызова, вывод инструмента, URL и текст страниц в эти события не
попадают: интерфейс показывает действие, статус, длительность и причину.
`tool.detail` — отдельное событие с маскированными и ограниченными превью;
его собирает `tool_detail_payload`, а маскирование выполняет projection.
Форма payload закреплена `TypedDict`; наружу функции отдают обычный `dict`,
потому что конверт события сериализуется в JSON.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast

from src.application.i18n import DEFAULT_LOCALE, resolve

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    'DELEGATION_STATUSES',
    'ERROR_CODES',
    'MAX_ARGS_PREVIEW',
    'MAX_RESULT_PREVIEW',
    'TOOL_AFFECTS',
    'TOOL_ERROR_CODE_ALIASES',
    'DelegationDeltaPayload',
    'DelegationInterruptPayload',
    'DelegationReasoningPayload',
    'DelegationResultPayload',
    'DelegationStartPayload',
    'DelegationStatus',
    'DelegationStatusPayload',
    'ToolDetailPayload',
    'ToolOutcome',
    'ToolResultPayload',
    'ToolRetry',
    'ToolStartPayload',
    'answer_caveat',
    'delegation_delta_payload',
    'delegation_reasoning_payload',
    'delegation_result_payload',
    'delegation_start_payload',
    'delegation_status_payload',
    'normalize_error_code',
    'sanitize_server_label',
    'split_mcp_tool',
    'tool_affects',
    'tool_result_payload',
    'tool_start_payload',
]

type ToolOutcome = Literal['ok', 'empty', 'error', 'cancelled', 'unknown']
type ToolRetry = Literal['none', 'scheduled', 'exhausted']
type DelegationStatus = Literal['running', 'waiting', 'complete', 'error', 'cancelled']

#: Статусы жизненного цикла субагента; неизвестный статус приводится к `error`.
DELEGATION_STATUSES: frozenset[str] = frozenset({'running', 'waiting', 'complete', 'error', 'cancelled'})


class ToolStartPayload(TypedDict):
    """Поля `tool.start`: кто и что вызвал, без аргументов."""

    call_id: str
    tool: str
    scope: str
    attempt: int
    affects: str
    server_label: str


class ToolResultPayload(TypedDict):
    """Поля `tool.result`/`tool.error`: итог попытки, без вывода инструмента."""

    call_id: str
    tool: str
    scope: str
    attempt: int
    outcome: ToolOutcome
    duration_ms: int
    error_code: str
    retry: ToolRetry
    affects: str
    server_label: str


class ToolDetailPayload(TypedDict):
    """Поля `tool.detail`: маскированные превью аргументов и результата.

    Событие относится к классу пользовательского содержимого, а не к
    операционной телеметрии: только владелец run, с лимитами и маскированием.
    """

    call_id: str
    tool: str
    args_preview: str
    result_preview: str
    args_truncated: bool
    result_truncated: bool
    preview_format: str


#: Лимиты превью: журнал не должен расти от одного tool-вывода.
MAX_ARGS_PREVIEW = 1200
MAX_RESULT_PREVIEW = 2000


class DelegationStartPayload(TypedDict):
    """Поля `delegation.start`: тип субагента, без текста задания."""

    call_id: str
    subagent: str
    scope: str


class DelegationResultPayload(TypedDict):
    """Поля `delegation.result`: итог работы субагента, без его ответа."""

    call_id: str
    subagent: str
    scope: str
    outcome: ToolOutcome
    duration_ms: int
    error_code: str


class DelegationDeltaPayload(TypedDict):
    """Поля `delegation.delta`: фрагмент видимого ответа субагента."""

    call_id: str
    subagent: str
    text: str
    seq_in_agent: int


class DelegationReasoningPayload(TypedDict):
    """Поля `delegation.reasoning`: фрагмент thinking-контента субагента."""

    call_id: str
    subagent: str
    text: str
    collapsed: bool


class DelegationStatusPayload(TypedDict):
    """Поля `delegation.status`: стадия жизненного цикла субагента."""

    call_id: str
    subagent: str
    status: DelegationStatus


class DelegationInterruptPayload(TypedDict):
    """Поля `delegation.interrupt`: кто инициировал HITL-прерывание.

    Событие не публикуется в журнал: обёртка субагента сообщает владельца
    прерывания до того, как LangGraph отдаст чанк `__interrupt__`. `call_id`
    связывает событие с конкретным вызовом субагента; consumer для выбора
    владельца использует `subagent`.
    """

    call_id: str
    subagent: str


#: Причина сбоя: закрытый каталог, чтобы UI не показывал текст исключения.
ERROR_CODES: frozenset[str] = frozenset(
    {
        'source_unavailable',
        'timeout',
        'rate_limited',
        'not_found',
        'access_denied',
        'auth_required',
        'unsupported_format',
        'version_conflict',
        'invalid_input',
        'unknown_outcome',
        'limit_reached',
        'loop_detected',
        'screening_blocked',
        'internal',
    }
)

#: Сырые коды из конвертов инструментов и MCP, которых нет в каталоге:
#: сводятся к ближайшему каноническому, а не к `internal`.
TOOL_ERROR_CODE_ALIASES: dict[str, str] = {
    'already_resolved': 'version_conflict',
    'approval_pending': 'version_conflict',
    'authorization_required': 'auth_required',
    'busy': 'version_conflict',
    'denied': 'access_denied',
    'disabled': 'source_unavailable',
    'expired': 'version_conflict',
    'failed': 'internal',
    'forbidden': 'access_denied',
    'idempotency_conflict': 'version_conflict',
    'invalid_argument': 'invalid_input',
    'invalid_command': 'invalid_input',
    'invalid_token': 'auth_required',
    'mcp_error': 'source_unavailable',
    'mcp_unavailable': 'source_unavailable',
    'memory_epoch_changed': 'version_conflict',
    'operation_in_progress': 'version_conflict',
    'proposal_mismatch': 'version_conflict',
    'provider_unavailable': 'source_unavailable',
    'read_disabled': 'source_unavailable',
    'read_paused': 'source_unavailable',
    'recursion_limit_exceeded': 'limit_reached',
    'schema_version_mismatch': 'version_conflict',
    'too_many_attempts': 'rate_limited',
    'tool_not_found': 'not_found',
    'unauthenticated': 'auth_required',
    'unavailable': 'source_unavailable',
}

#: Проверка, которую закрывал инструмент. Нужна, чтобы пометить ответ честно.
TOOL_AFFECTS: dict[str, str] = {
    'fetch_public_document': 'public_page',
    'search_public_web': 'web_search',
    'search_memory': 'memory',
    # Инструменты с побочными эффектами: неизвестный исход такого вызова
    # означает не «часть данных», а незавершённую запись.
    'propose_memory_note': 'memory',
    'propose_support_issue': 'support_issue',
    'execute': 'shell_execution',
}

#: Проверка, которую не удалось выполнить → ключ каталога с подписью.
#: Тексты живут в `config/i18n/*.toml`: оговорка к ответу видна в `locale=en`.
_AFFECT_KEYS: dict[str, str] = {
    'public_page': 'chat.affect.public_page',
    'web_search': 'chat.affect.web_search',
    'memory': 'chat.affect.memory',
    'shell_execution': 'chat.affect.shell_execution',
    'support_issue': 'chat.affect.support_issue',
    'external_service': 'chat.affect.external_service',
}

#: Неизвестная проверка называется обобщённо, но на языке интерфейса.
_AFFECT_UNKNOWN_KEY = 'chat.affect.unknown'

#: Имя субагента: внутренний идентификатор спецификации, не пользовательский текст.
_SUBAGENT_ALLOWED = re.compile(r'[^a-z0-9_\-]')
_MAX_SUBAGENT = 64

#: Предел фрагмента стрима: один чанк не должен раздувать журнал и событие.
_MAX_DELEGATION_TEXT = 2000

#: Максимальная длина подписи MCP-сервера в интерфейсе.
_MAX_SERVER_LABEL = 32

#: Префикс и минимальное число частей имени `mcp__<server>__<tool>`.
_MCP_PREFIX = 'mcp'
_MCP_PARTS = 3

#: Разрешённые символы подписи: пользователь мог назвать сервер как угодно.
_LABEL_ALLOWED = re.compile(r'[^\w\s\-.]', re.UNICODE)

#: Похоже на секрет или служебный идентификатор: такую подпись не показываем.
_LABEL_FORBIDDEN = re.compile(r'(://|@|token|secret|api[_-]?key|bearer)', re.IGNORECASE)


def split_mcp_tool(name: str) -> tuple[str, str] | None:
    """Разобрать `mcp__<server>__<tool>` на части; для обычных инструментов — `None`."""
    parts = name.split('__')
    if len(parts) < _MCP_PARTS or parts[0] != _MCP_PREFIX:
        return None
    return parts[1], '__'.join(parts[2:])


def sanitize_server_label(raw: str) -> str:
    """Привести имя MCP-сервера к безопасной подписи.

    Возвращает пустую строку, если имя похоже на URL, email, токен или состоит
    только из служебных символов: лучше «внешний сервис», чем утечка.

    Args:
        raw: Пользовательское имя сервера.

    Returns:
        Подпись до 32 символов или пустая строка.
    """
    cleaned = ' '.join(raw.split())
    if not cleaned or _LABEL_FORBIDDEN.search(cleaned):
        return ''
    cleaned = _LABEL_ALLOWED.sub('', cleaned).strip(' ._-')
    return cleaned[:_MAX_SERVER_LABEL]


def tool_affects(tool: str) -> str:
    """Вернуть проверку, которую закрывает инструмент (`''` — неизвестно)."""
    if split_mcp_tool(tool) is not None:
        return 'external_service'
    return TOOL_AFFECTS.get(tool, '')


def normalize_error_code(raw: str) -> str:
    """Привести сырой код конверта к каталогу; неизвестный становится `internal`."""
    canonical = TOOL_ERROR_CODE_ALIASES.get(raw, raw)
    return canonical if canonical in ERROR_CODES else 'internal'


def tool_start_payload(*, call_id: str, tool: str, scope: str = 'root', attempt: int = 1) -> dict[str, Any]:
    """Собрать payload начала вызова.

    Args:
        call_id: Идентификатор вызова от модели (стабилен для всех попыток).
        tool: Имя инструмента; неизвестное имя допустимо.
        scope: `root` или идентификатор субагента.
        attempt: Номер попытки, начиная с 1.

    Returns:
        Payload только из разрешённых полей.
    """
    payload: ToolStartPayload = ToolStartPayload(
        call_id=call_id[:64],
        tool=tool[:120],
        scope=scope[:64] or 'root',
        attempt=max(1, attempt),
        affects=tool_affects(tool),
        server_label=_server_label(tool),
    )
    return dict(payload)


def tool_result_payload(
    *,
    call_id: str,
    tool: str,
    outcome: ToolOutcome,
    duration_ms: int,
    error_code: str = '',
    retry: ToolRetry = 'none',
    scope: str = 'root',
    attempt: int = 1,
) -> dict[str, Any]:
    """Собрать payload завершения вызова.

    Args:
        call_id: Идентификатор вызова.
        tool: Имя инструмента.
        outcome: Итог: `ok`, `empty`, `error`, `unknown`.
        duration_ms: Длительность попытки.
        error_code: Код причины для `error`; приводится к каталогу.
        retry: Что делает политика повторов.
        scope: `root` или идентификатор субагента.
        attempt: Номер попытки.

    Returns:
        Payload только из разрешённых полей.
    """
    payload: ToolResultPayload = ToolResultPayload(
        call_id=call_id[:64],
        tool=tool[:120],
        scope=scope[:64] or 'root',
        attempt=max(1, attempt),
        outcome=outcome,
        duration_ms=max(0, duration_ms),
        error_code=normalize_error_code(error_code) if outcome == 'error' else '',
        retry=retry,
        affects=tool_affects(tool),
        server_label=_server_label(tool),
    )
    return dict(payload)


def tool_detail_payload(
    *,
    call_id: str,
    tool: str,
    args_preview: str,
    result_preview: str,
    preview_format: str = 'text',
) -> dict[str, Any]:
    """Собрать превью вызова с жёсткими лимитами.

    Args:
        call_id: Идентификатор вызова.
        tool: Имя инструмента.
        args_preview: Уже маскированные аргументы.
        result_preview: Уже маскированный результат.
        preview_format: `json` или `text` — подсказка для рендера.

    Returns:
        Payload с флагами усечения; строки обрезаны по константам модуля.
    """
    args_text, args_truncated = _truncate(args_preview, MAX_ARGS_PREVIEW)
    result_text, result_truncated = _truncate(result_preview, MAX_RESULT_PREVIEW)
    payload: ToolDetailPayload = ToolDetailPayload(
        call_id=call_id[:64],
        tool=tool[:120],
        args_preview=args_text,
        result_preview=result_text,
        args_truncated=args_truncated,
        result_truncated=result_truncated,
        preview_format=preview_format if preview_format in {'json', 'text'} else 'text',
    )
    return dict(payload)


def _truncate(text: str, limit: int) -> tuple[str, bool]:
    """Обрезать строку по лимиту, сохранив маркер усечения."""
    if len(text) <= limit:
        return text, False
    return f'{text[:limit].rstrip()}\n…', True


def _server_label(tool: str) -> str:
    """Подпись сервера только для MCP-инструментов."""
    parsed = split_mcp_tool(tool)
    if parsed is None:
        return ''
    return sanitize_server_label(parsed[0])


def answer_caveat(items: Iterable[tuple[str, str]], *, locale: str = DEFAULT_LOCALE) -> str:
    """Сформулировать оговорку к ответу, если проверка осталась невыполненной.

    Неизвестный исход называется по затронутой проверке, если она известна: так
    оговорка не утверждает «внешнее действие» для незавершённого чтения или
    субагента. Тексты берутся из каталога подписей, поэтому `locale=en` не
    получает русскую оговорку.

    Args:
        items: Пары «итог вызова, затронутая проверка» в порядке появления.
        locale: Язык интерфейса аккаунта.

    Returns:
        Текст оговорки или пустая строка, если все проверки выполнены.
    """
    for outcome, affects in items:
        if outcome == 'unknown':
            if affects:
                return resolve('chat.caveat.unknown_affect', locale, affect=_affect_label(affects, locale))
            return resolve('chat.caveat.unknown', locale)
        if outcome != 'error':
            continue
        if affects:
            return resolve('chat.caveat.error_affect', locale, affect=_affect_label(affects, locale))
        return resolve('chat.caveat.error', locale)
    return ''


def _affect_label(affects: str, locale: str) -> str:
    """Подпись затронутой проверки; неизвестный код сводится к обобщённой."""
    key = _AFFECT_KEYS.get(affects)
    return resolve(key, locale) if key is not None else resolve(_AFFECT_UNKNOWN_KEY, locale)


def sanitize_subagent(raw: str) -> str:
    """Оставить от имени субагента только безопасный идентификатор."""
    cleaned = _SUBAGENT_ALLOWED.sub('', raw.strip().lower())
    return cleaned[:_MAX_SUBAGENT]


def delegation_start_payload(*, call_id: str, subagent: str, scope: str = 'root') -> dict[str, Any]:
    """Собрать payload начала работы субагента.

    Args:
        call_id: Идентификатор вызова `task` от модели.
        subagent: Тип субагента из аргументов вызова.
        scope: `root` или идентификатор родительской области.

    Returns:
        Payload без описания задачи: текст задания может содержать данные пользователя.
    """
    payload: DelegationStartPayload = DelegationStartPayload(
        call_id=call_id[:64],
        subagent=sanitize_subagent(subagent),
        scope=scope[:64] or 'root',
    )
    return dict(payload)


def delegation_result_payload(
    *,
    call_id: str,
    subagent: str,
    outcome: ToolOutcome,
    duration_ms: int,
    error_code: str = '',
    scope: str = 'root',
) -> dict[str, Any]:
    """Собрать payload завершения работы субагента."""
    payload: DelegationResultPayload = DelegationResultPayload(
        call_id=call_id[:64],
        subagent=sanitize_subagent(subagent),
        scope=scope[:64] or 'root',
        outcome=outcome,
        duration_ms=max(0, duration_ms),
        error_code=normalize_error_code(error_code) if outcome == 'error' else '',
    )
    return dict(payload)


def delegation_delta_payload(*, call_id: str, subagent: str, text: str, seq_in_agent: int) -> dict[str, Any]:
    """Собрать payload фрагмента ответа субагента.

    Args:
        call_id: Идентификатор вызова `task`, к которому относится стрим.
        subagent: Тип субагента из `delegation.start`.
        text: Фрагмент видимого ответа без аргументов инструментов.
        seq_in_agent: Монотонный номер фрагмента внутри одного вызова.

    Returns:
        Payload только из разрешённых полей; текст обрезан до 2000 символов.
    """
    payload: DelegationDeltaPayload = DelegationDeltaPayload(
        call_id=call_id[:64],
        subagent=sanitize_subagent(subagent),
        text=text[:_MAX_DELEGATION_TEXT],
        seq_in_agent=max(0, int(seq_in_agent)),
    )
    return dict(payload)


def delegation_reasoning_payload(*, call_id: str, subagent: str, text: str) -> dict[str, Any]:
    """Собрать payload фрагмента reasoning субагента.

    Reasoning показывается свёрнутым по умолчанию и не содержит аргументов
    инструментов: `collapsed` передаёт это решение потребителю.

    Args:
        call_id: Идентификатор вызова `task`.
        subagent: Тип субагента из `delegation.start`.
        text: Фрагмент thinking-контента.

    Returns:
        Payload только из разрешённых полей; текст обрезан до 2000 символов.
    """
    payload: DelegationReasoningPayload = DelegationReasoningPayload(
        call_id=call_id[:64],
        subagent=sanitize_subagent(subagent),
        text=text[:_MAX_DELEGATION_TEXT],
        collapsed=True,
    )
    return dict(payload)


def delegation_status_payload(*, call_id: str, subagent: str, status: str) -> dict[str, Any]:
    """Собрать payload смены статуса субагента.

    Неизвестный статус приводится к `error`: UI не должен получать произвольную
    строку из рантайма.

    Args:
        call_id: Идентификатор вызова `task`.
        subagent: Тип субагента из `delegation.start`.
        status: `running`, `waiting`, `complete`, `error` или `cancelled`.

    Returns:
        Payload только из разрешённых полей.
    """
    payload: DelegationStatusPayload = DelegationStatusPayload(
        call_id=call_id[:64],
        subagent=sanitize_subagent(subagent),
        status=cast('DelegationStatus', status) if status in DELEGATION_STATUSES else 'error',
    )
    return dict(payload)
