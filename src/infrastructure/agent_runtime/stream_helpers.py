"""Разбор чанков LangGraph и перенос ошибок рантайма на границу UI.

Модуль не зависит ни от проекции, ни от исполнителя: обе стороны берут отсюда
один и тот же разбор формата чанка и одну таблицу типизированных ошибок, поэтому
отдельный файл не создаёт цикла и не дублирует правила.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from typing import Any

from langchain_core.messages import AIMessage
from langgraph.errors import GraphRecursionError

from src.agent_core.models import (
    ChatModelError,
    ProviderConfigError,
    ProviderNotInstalledError,
    UnknownProviderError,
)
from src.agent_core.registry import AgentAccessDeniedError, UnknownAgentError
from src.application.errors import (
    ApplicationError,
    ForbiddenError,
    InternalApplicationError,
    InvalidCommandError,
    NotFoundError,
    ProviderUnavailableError,
    RecursionLimitError,
)
from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.infrastructure.logging import get_logger

_log = get_logger(__name__)

#: Длина пары `(mode, payload)` в мультирежимном стриме LangGraph.
_MODE_CHUNK_LEN = 2

#: Ключ, которым LangGraph публикует прерывание HITL в чанке `updates`.
_INTERRUPT_KEY = '__interrupt__'

#: Ошибки рантайма, которые нельзя показывать как «внутренний сбой».
_ERROR_MAPPING: tuple[tuple[type[BaseException], type[ApplicationError]], ...] = (
    (UnknownAgentError, NotFoundError),
    (AgentAccessDeniedError, ForbiddenError),
    (ChatModelError, ProviderUnavailableError),
    (InvalidCommandError, InvalidCommandError),
    (GraphRecursionError, RecursionLimitError),
)

#: Безопасные сообщения для границы UI: внутренний текст исключения остаётся в логах.
_SAFE_ERROR_MESSAGES: dict[type[ApplicationError], str] = {
    NotFoundError: 'Запрошенный агент недоступен.',
    ForbiddenError: 'Недостаточно прав для этого действия.',
    ProviderUnavailableError: 'Провайдер модели временно недоступен. Повторите попытку позже.',
    InvalidCommandError: 'Не удалось запустить модель: проверьте провайдера и ключ в настройках.',
    RecursionLimitError: 'Агент не завершил задачу в допустимом числе шагов. Уточните запрос или разбейте его на части.',
    InternalApplicationError: 'Внутренняя ошибка. Попробуйте ещё раз.',
}


def _split_stream_chunk(chunk: Any) -> tuple[str | None, Any]:
    """Разделить чанк стрима LangGraph на `(mode, payload)` (v1 и v2 форматы)."""
    if isinstance(chunk, Mapping) and 'type' in chunk and 'data' in chunk:
        return str(chunk.get('type')), chunk.get('data')
    if isinstance(chunk, tuple) and len(chunk) == _MODE_CHUNK_LEN and isinstance(chunk[0], str):
        return chunk[0], chunk[1]
    return None, chunk


def _chunk_message(payload: Any) -> Any:
    """Вернуть сообщение из payload режима `messages` (пара с metadata)."""
    return payload[0] if isinstance(payload, tuple) and payload else payload


def _chunk_text(payload: Any) -> str:
    """Извлечь текст ответа модели из чанка `messages`, игнорируя остальные сообщения.

    Режим `messages` (v1) отдаёт любое сообщение графа, включая `ToolMessage`,
    поэтому текст берётся только из AI-сообщений: вывод инструмента принадлежит
    карточке (`tool.result`/`tool.detail`), а не ответу ассистента. Признак —
    `isinstance(..., AIMessage)`, потому что `AIMessageChunk.type` равен
    `'AIMessageChunk'`, а не `'ai'`; сравнение по `type` отсекло бы дельты.
    """
    message = _chunk_message(payload)
    if not isinstance(message, AIMessage):
        return ''
    content = getattr(message, 'content', '')
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping) and block.get('type') in {None, 'text'}:
                parts.append(str(block.get('text', '')))
        return ''.join(parts)
    return ''


def _chunk_reasoning(payload: Any) -> str:
    """Извлечь reasoning-фрагмент модели из того же чанка `messages`.

    Сначала читаются унифицированные `content_blocks` (`type='reasoning'`,
    текст в `reasoning`), затем фолбэк `additional_kwargs['reasoning_content']`
    для провайдеров, которые ещё не переводят ответ в v1-блоки.
    """
    message = _chunk_message(payload)
    if not isinstance(message, AIMessage):
        return ''
    blocks = getattr(message, 'content_blocks', None)
    if isinstance(blocks, Sequence) and not isinstance(blocks, (str, bytes)):
        parts = [
            str(block.get('reasoning') or '')
            for block in blocks
            if isinstance(block, Mapping) and block.get('type') == 'reasoning'
        ]
        text = ''.join(parts)
        if text:
            return text
    extra = getattr(message, 'additional_kwargs', None)
    if isinstance(extra, Mapping):
        raw = extra.get('reasoning_content')
        if isinstance(raw, str):
            return raw
    return ''


#: Закрытый реестр машинных причин `provider_unavailable` для UI-перевода.
PROVIDER_UNAVAILABLE_REASONS: frozenset[str] = frozenset(
    {
        'invalid_key',
        'forbidden',
        'model_or_url_not_found',
        'rate_limited',
        'server_error',
        'bad_request',
        'timeout',
        'request_too_large',
        'connection_failed',
        'config_error',
        'provider_error',
    }
)

#: Ответы провайдера модели: причина для UI и безопасное сообщение для человека.
_PROVIDER_STATUS_ERRORS: dict[int, tuple[str, str]] = {
    400: ('bad_request', 'Провайдер отклонил запрос. Проверьте параметры и длину контекста.'),
    401: ('invalid_key', 'Провайдер отклонил ключ доступа. Проверьте ключ в настройках.'),
    403: ('forbidden', 'Провайдер запретил доступ к модели. Проверьте ключ и права.'),
    404: (
        'model_or_url_not_found',
        'Провайдер не нашёл модель или адрес. Проверьте base_url (обычно нужен /v1) и идентификатор модели.',
    ),
    408: ('timeout', 'Провайдер не ответил вовремя. Повторите попытку позже.'),
    413: ('request_too_large', 'Запрос слишком большой: сократите контекст.'),
    422: ('bad_request', 'Провайдер отклонил запрос. Проверьте параметры и длину контекста.'),
    429: ('rate_limited', 'Провайдер ограничил частоту запросов. Повторите попытку позже.'),
}

#: Ответ провайдера без подробностей: текст исключения остаётся в логе.
_PROVIDER_SERVER_ERROR = 'Провайдер модели ответил ошибкой. Повторите попытку позже.'
_PROVIDER_CONNECTION_ERROR = 'Не удалось подключиться к провайдеру модели. Проверьте адрес и сеть.'
_PROVIDER_CONFIG_ERROR = 'Провайдер модели настроен неверно: проверьте ключ, модель и адрес.'

#: С этого кода ответ провайдера считается серверным сбоем, а не отказом доступа.
_PROVIDER_SERVER_ERROR_STATUS = 500

#: Имена транспортных исключений OpenAI-клиента: у них нет HTTP-статуса.
_PROVIDER_CONNECTION_ERRORS: frozenset[str] = frozenset({'APIConnectionError', 'APITimeoutError'})

#: Ошибки конфигурации модели: повтор не поможет, поэтому сообщение не просит повторить.
_PROVIDER_CONFIG_ERRORS: tuple[type[BaseException], ...] = (
    ProviderConfigError,
    ProviderNotInstalledError,
    UnknownProviderError,
)


def _provider_error(exc: BaseException) -> tuple[str, str] | None:
    """Назвать отказ HTTP-провайдера: `(безопасное сообщение, причина)`.

    Текст исключения не показывается: в нём бывает адрес, тело ответа и ключ.
    `None` — исключение не от провайдера.
    """
    status = getattr(exc, 'status_code', None)
    if isinstance(status, int):
        if status >= _PROVIDER_SERVER_ERROR_STATUS:
            return _PROVIDER_SERVER_ERROR, 'server_error'
        mapped = _PROVIDER_STATUS_ERRORS.get(status)
        if mapped is None:
            return None
        reason, message = mapped
        return message, reason
    if type(exc).__name__ in _PROVIDER_CONNECTION_ERRORS:
        return _PROVIDER_CONNECTION_ERROR, 'connection_failed'
    return None


def _retry_after_seconds(exc: BaseException) -> int | None:
    """Достать `Retry-After` из атрибута или заголовка ответа, если он есть."""
    raw = getattr(exc, 'retry_after', None)
    if raw is None:
        response = getattr(exc, 'response', None)
        headers = getattr(response, 'headers', None)
        if isinstance(headers, Mapping):
            for name, value in headers.items():
                if str(name).lower() == 'retry-after':
                    raw = value
                    break
    if raw is None:
        return None
    try:
        return max(0, int(float(raw)))
    except TypeError, ValueError:
        return None


def _with_reason(details: dict[str, Any] | None, reason: str) -> dict[str, Any]:
    """Добавить машинную причину к деталям, не мутируя переданный словарь."""
    merged = dict(details or {})
    merged['reason'] = reason
    return merged


def _translate_runtime_error(exc: BaseException, *, details: dict[str, Any] | None = None) -> ApplicationError:
    """Перевести исключение рантайма в типизированную ошибку с безопасным текстом.

    Внутренний текст исключения (пути, SQL, ответы провайдера) не покидает процесс:
    он пишется в лог, а на границу UI уходит стабильное сообщение из
    `_SAFE_ERROR_MESSAGES`. `details` — машинная диагностика сценария (лимит,
    счётчики, последний инструмент) без аргументов и PII; для провайдера сюда
    добавляется машинная `reason`.
    """
    provider_failure = _provider_error(exc)
    if provider_failure is not None:
        message, reason = provider_failure
        merged = _with_reason(details, reason)
        if reason == 'rate_limited':
            retry_after = _retry_after_seconds(exc)
            if retry_after is not None:
                merged['retry_after_seconds'] = retry_after
        return ProviderUnavailableError(message, details=merged)
    if isinstance(exc, _PROVIDER_CONFIG_ERRORS):
        return ProviderUnavailableError(_PROVIDER_CONFIG_ERROR, details=_with_reason(details, 'config_error'))
    for exc_type, app_type in _ERROR_MAPPING:
        if isinstance(exc, exc_type):
            if app_type is ProviderUnavailableError:
                return ProviderUnavailableError(
                    _SAFE_ERROR_MESSAGES[app_type],
                    details=_with_reason(details, 'provider_error'),
                )
            return app_type(_SAFE_ERROR_MESSAGES[app_type], details=details)
    return InternalApplicationError(_SAFE_ERROR_MESSAGES[InternalApplicationError], details=details)


def _interrupt_count(chunk: Any, payload: Any = None) -> int | None:
    """Вернуть число HITL-прерываний в чанке либо `None`, если прерывания нет."""
    for candidate in (chunk, payload):
        if not isinstance(candidate, Mapping):
            continue
        raw = candidate.get('interrupts') if 'interrupts' in candidate else candidate.get(_INTERRUPT_KEY)
        if raw:
            return max(1, len(tuple(raw)) if isinstance(raw, (list, tuple)) else 1)
    return None


def _batch_id(run_id: str, actions: Sequence[Mapping[str, Any]]) -> str:
    """Детерминированный идентификатор interrupt'а.

    Retry того же interrupt'а (после сбоя процесса) должен дать тот же `batch_id`,
    иначе `(run_id, batch_id, proposal_hash)` создаст дубликаты предложений.
    """
    keys = '|'.join(str(action.get('id') or '') for action in actions)
    return hashlib.sha256(f'{run_id}:{keys}'.encode()).hexdigest()[:32]


def _interrupt_actions(source: Any) -> list[dict[str, Any]]:
    """Извлечь `action_requests` из чанка или payload прерывания HITL."""
    if isinstance(source, tuple) and len(source) == _MODE_CHUNK_LEN:
        source = source[1]
    raw: Any = None
    if isinstance(source, Mapping):
        raw = source.get(_INTERRUPT_KEY) or source.get('interrupts')
    actions: list[dict[str, Any]] = []
    for item in raw or ():
        value = getattr(item, 'value', item)
        if not isinstance(value, Mapping):
            continue
        requests = value.get('action_requests')
        if isinstance(requests, Sequence) and not isinstance(requests, (str, bytes)):
            actions.extend(dict(request) for request in requests if isinstance(request, Mapping))
    return actions


def _payload_messages(payload: Any) -> tuple[Any, ...]:
    """Вернуть сообщения из чанка/снимка состояния, если они есть."""
    if isinstance(payload, Mapping):
        messages = payload.get('messages')
        if isinstance(messages, Sequence) and not isinstance(messages, (str, bytes)):
            return tuple(messages)
        return ()
    if isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
        message = payload[0] if payload else None
        return (message,) if message is not None else ()
    return (payload,) if payload is not None else ()


def _run_span_attributes(  # noqa: C901, PLR0912, PLR0913 - плоский набор необязательных атрибутов
    usage: dict[str, float | int] | None,
    *,
    provider: str,
    model_name: str,
    degraded_reason: str | None,
    run_metrics: Mapping[str, int] | None = None,
    error_code: str | None = None,
    run_status: str | None = None,
    queue_wait_ms: int | None = None,
    checkpoint_ms: int | None = None,
) -> dict[str, str | int | float]:
    """Собрать OTel-атрибуты экономики и латентности запуска."""
    attributes: dict[str, str | int | float] = {}
    if provider:
        attributes['run.provider'] = provider
    if model_name:
        attributes['run.model'] = model_name
    if degraded_reason:
        attributes['run.degraded_reason'] = degraded_reason
    if error_code:
        attributes['run.error_code'] = error_code
    if run_status:
        attributes['run.status'] = run_status
    if isinstance(queue_wait_ms, int) and not isinstance(queue_wait_ms, bool) and queue_wait_ms >= 0:
        attributes['run.queue_wait_ms'] = queue_wait_ms
    if isinstance(checkpoint_ms, int) and not isinstance(checkpoint_ms, bool) and checkpoint_ms >= 0:
        attributes['run.checkpoint_ms'] = checkpoint_ms
    if run_metrics:
        for key in ('first_token_ms', 'tool_calls', 'tool_failures', 'queue_wait_ms', 'checkpoint_ms'):
            value = run_metrics.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                attributes.setdefault(f'run.{key}', value)
    if not usage:
        return attributes
    for key in ('input_tokens', 'output_tokens', 'total_tokens', 'cache_read_tokens', 'cache_creation_tokens'):
        tokens = usage.get(key)
        if isinstance(tokens, int) and not isinstance(tokens, bool):
            attributes[f'run.{key}'] = tokens
    cost = usage.get('cost_usd')
    if isinstance(cost, (int, float)):
        attributes['run.cost_usd'] = float(cost)
    return attributes


def _set_span_metrics(  # noqa: PLR0913 - единый набор атрибутов запуска
    usage: dict[str, float | int] | None,
    *,
    provider: str,
    model_name: str,
    degraded_reason: str | None,
    run_metrics: Mapping[str, int] | None = None,
    error_code: str | None = None,
    run_status: str | None = None,
    queue_wait_ms: int | None = None,
    checkpoint_ms: int | None = None,
) -> None:
    """Добавить экономику запуска в текущий OTel-спан (Phoenix), если он есть.

    Наблюдаемость не должна ронять run: при отсутствии SDK/спана или ошибке
    атрибуты просто не пишутся.
    """
    try:
        from opentelemetry import trace  # noqa: PLC0415 - опциональная зависимость наблюдаемости
    except Exception:  # noqa: BLE001 - отсутствие SDK не является ошибкой запуска
        return
    span = trace.get_current_span()
    if not span.is_recording():
        return
    attributes = _run_span_attributes(
        usage,
        provider=provider,
        model_name=model_name,
        degraded_reason=degraded_reason,
        run_metrics=run_metrics,
        error_code=error_code,
        run_status=run_status,
        queue_wait_ms=queue_wait_ms,
        checkpoint_ms=checkpoint_ms,
    )
    try:
        for attribute_name, attribute_value in attributes.items():
            span.set_attribute(attribute_name, attribute_value)
    except Exception:  # noqa: BLE001 - наблюдаемость не должна ронять run
        _log.debug('не удалось записать метрики запуска в спан', extra={'run_span_error': True})


def _set_span_status(status: str) -> None:
    """Записать терминальный статус запуска в текущий OTel-спан (best-effort)."""
    if not status:
        return
    try:
        from opentelemetry import trace  # noqa: PLC0415 - опциональная зависимость наблюдаемости
    except Exception:  # noqa: BLE001 - отсутствие SDK не является ошибкой запуска
        return
    span = trace.get_current_span()
    if not span.is_recording():
        return
    try:
        span.set_attribute('run.status', status)
    except Exception:  # noqa: BLE001 - наблюдаемость не должна ронять run
        _log.debug('не удалось записать статус запуска в спан', extra={'run_span_error': True})


def _set_span_error(code: str) -> None:
    """Записать код терминальной ошибки в текущий OTel-спан (best-effort)."""
    if not code:
        return
    try:
        from opentelemetry import trace  # noqa: PLC0415 - опциональная зависимость наблюдаемости
    except Exception:  # noqa: BLE001 - отсутствие SDK не является ошибкой запуска
        return
    span = trace.get_current_span()
    if not span.is_recording():
        return
    try:
        span.set_attribute('run.error_code', code)
    except Exception:  # noqa: BLE001 - наблюдаемость не должна ронять run
        _log.debug('не удалось записать код ошибки в спан', extra={'run_span_error': True})


def _terminal_failed_event(
    exc: BaseException,
    *,
    details: dict[str, Any] | None = None,
) -> RuntimeEvent:
    """Собрать терминальное событие `failed` с типизированной ошибкой и OTel-атрибутами."""
    payload = _translate_runtime_error(exc, details=details).to_payload()
    _set_span_error(str(payload.get('code') or ''))
    _set_span_status(RunStatus.FAILED.value)
    return RuntimeEvent(
        EventKind.RUN_TERMINAL,
        {
            'status': RunStatus.FAILED.value,
            'error': payload,
        },
    )


def _batch_failure_events(
    *,
    actions: int,
    proposals: int,
    agent_id: str,
    interrupts: int,
    run_id: str = '',
    user_id: str = '',
) -> list[RuntimeEvent]:
    """Собрать терминальный отказ, если HITL-batch нельзя подтвердить целиком.

    Args:
        actions: Сколько `action_requests` пришло в interrupt.
        proposals: Сколько durable-предложений удалось создать.
        agent_id: Агент запуска (для лога).
        interrupts: Число interrupt'ов (для лога).
        run_id: Запуск для корреляции лога.
        user_id: Владелец запуска для корреляции лога.

    Returns:
        Одно терминальное событие `failed` с честной причиной.
    """
    code = 'proposal_unavailable' if proposals == 0 else 'proposal_partial'
    message = (
        'Подтверждение не подготовлено: предложение не построено.'
        if proposals == 0
        else 'Часть действий не прошла проверку, поэтому подтверждение целиком не подготовлено. Повторите запрос.'
    )
    _log.error(
        'HITL-прерывание не может быть подтверждено целиком',
        extra={
            'agent': agent_id,
            'run_id': run_id,
            'user_id': user_id,
            'interrupts': interrupts,
            'actions': actions,
            'proposals': proposals,
        },
    )
    return [
        RuntimeEvent(
            EventKind.RUN_TERMINAL,
            {'status': RunStatus.FAILED.value, 'error': {'code': code, 'message': message}},
        )
    ]
