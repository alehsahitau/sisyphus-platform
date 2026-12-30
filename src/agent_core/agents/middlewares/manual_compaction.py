"""Оркестрация ручного `/compact [focus]` поверх `ContextEditSummarizationMiddleware`.

Вынесено из `summarization.py`, чтобы сохранить размер модулей в рамках лимита
и держать ручное сжатие (проверку границы, защиту от повторов, изолированный
фокус и восстановление после сбоя) отдельно от автосжатия и `prepare_ahead`.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

from deepagents.middleware.summarization import (
    SUMMARIZATION_EVENT_KEY,
    SUMMARIZATION_SESSION_ID_KEY,
    SummarizationEvent,
    _cutoff_message_id,
    _drop_bound_reasoning,
)
from langchain.agents.middleware.types import ExtendedModelResponse
from langchain_core.messages import HumanMessage
from langgraph.errors import GraphBubbleUp
from langgraph.types import Command

from src.agent_core.agents.middlewares.compaction_control import (
    MANUAL_COMPACTION_CONFIG_KEY,
    MANUAL_COMPACTION_REQUEST_ID_KEY,
    ManualCompactionDirective,
    ManualCompactionOutcome,
    build_compaction_focus_addendum,
    extract_manual_compaction_directive,
    is_safe_manual_compaction_boundary,
    record_compaction_result,
    record_summary_model_usage,
)
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from langchain.agents.middleware.types import ModelRequest, ModelResponse

__all__ = [
    'MANUAL_FOCUS_VAR',
    'apply_focus_to_agent_prompt_call',
    'atry_manual_compaction',
    'extract_directive_for_request',
    'install_focus_prompt_hook',
    'try_manual_compaction',
]

_log = get_logger(__name__)

#: Максимум записей LRU-памяти уже выполненных ручных сжатий (`/compact`).
_MAX_MANUAL_REQUEST_MARKS = 256
#: Минимум реальных (не-сводка) сообщений в сжимаемой части для ручного сжатия.
_MIN_MANUAL_COMPACTABLE_MESSAGES = 2

#: Текущий недоверенный фокус ручного сжатия (ContextVar без мутации шаблона).
MANUAL_FOCUS_VAR: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    'sisyphus_manual_compaction_focus',
    default=None,
)


def _model_name_hint(model: Any) -> str:
    """Извлечь имя модели суммаризации для fallback-ключа бакета usage."""
    for attr in ('model_name', 'model'):
        value = getattr(model, attr, None)
        if isinstance(value, str):
            stripped = str(value).strip()
            if stripped:
                return stripped
    return ''


class _UsageRecordingSummaryModel:
    """Прозрачная обёртка `_summary_model`: передаёт usage вызова в ledger запуска."""

    def __init__(self, inner: Any, *, model_hint: str) -> None:
        self._inner = inner
        self._model_hint = model_hint

    def invoke(self, *args: Any, **kwargs: Any) -> Any:
        response = self._inner.invoke(*args, **kwargs)
        record_summary_model_usage(response, model_hint=self._model_hint)
        return response

    async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
        response = await self._inner.ainvoke(*args, **kwargs)
        record_summary_model_usage(response, model_hint=self._model_hint)
        return response

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _wrap_summary_handler(
    handler: Callable[[ModelRequest[Any]], Any],
) -> Callable[[ModelRequest[Any]], Any]:
    """Обернуть agent-prompt reuse `handler`, чтобы учесть usage и стоимость сводки."""

    def _wrapped(req: ModelRequest[Any]) -> Any:
        model_hint = _model_name_hint(req.model)
        result = handler(req)
        if inspect.isawaitable(result):

            async def _finish() -> Any:
                resolved = await result
                record_summary_model_usage(resolved, model_hint=model_hint)
                return resolved

            return _finish()
        record_summary_model_usage(result, model_hint=model_hint)
        return result

    return _wrapped


def install_focus_prompt_hook(middleware: Any) -> None:
    """Подключить фокусную добавку и учёт usage/cost суммаризатора без мутации шаблона."""
    base_format = middleware._lc_helper._format_summary_prompt

    def _format_with_focus(messages: list[Any]) -> str:
        prompt = str(base_format(messages))
        addendum = build_compaction_focus_addendum(MANUAL_FOCUS_VAR.get())
        return f'{prompt}{addendum}' if addendum else prompt

    middleware._lc_helper._format_summary_prompt = _format_with_focus

    base_overflow = getattr(middleware._lc_helper, '_overflow_retry_prompt', None)
    if callable(base_overflow):

        def _overflow_with_focus(messages: list[Any]) -> str | None:
            raw_prompt = base_overflow(messages)
            if raw_prompt is None:
                return None
            prompt = str(raw_prompt)
            addendum = build_compaction_focus_addendum(MANUAL_FOCUS_VAR.get())
            return f'{prompt}{addendum}' if addendum else prompt

        middleware._lc_helper._overflow_retry_prompt = _overflow_with_focus

    summary_model = getattr(middleware._lc_helper, '_summary_model', None)
    if summary_model is not None and not isinstance(summary_model, _UsageRecordingSummaryModel):
        hint = _model_name_hint(getattr(middleware, 'model', None)) or _model_name_hint(summary_model)
        middleware._lc_helper._summary_model = _UsageRecordingSummaryModel(summary_model, model_hint=hint)


def extract_directive_for_request(
    middleware: Any,
    request: ModelRequest[Any],
) -> ManualCompactionDirective | None:
    """Извлечь директиву `/compact` из контекста запуска или `request.runtime.config`."""
    context = middleware._context_values()
    if MANUAL_COMPACTION_CONFIG_KEY in context:
        return extract_manual_compaction_directive(context)
    runtime = getattr(request, 'runtime', None)
    config = getattr(runtime, 'config', None) if runtime is not None else None
    configurable = config.get('configurable') if isinstance(config, Mapping) else None
    if isinstance(configurable, Mapping) and MANUAL_COMPACTION_CONFIG_KEY in configurable:
        return extract_manual_compaction_directive(configurable)
    return None


def apply_focus_to_agent_prompt_call(
    middleware: Any,
    call: tuple[ModelRequest[Any], Callable[[ModelRequest[Any]], Any]] | None,
) -> tuple[ModelRequest[Any], Callable[[ModelRequest[Any]], Any]] | None:
    """Добавить изолированный фокус и учёт usage к agent-prompt reuse сводке."""
    if call is None:
        return None
    summary_request, handler = call
    wrapped_handler = _wrap_summary_handler(handler)
    addendum = build_compaction_focus_addendum(MANUAL_FOCUS_VAR.get())
    if not addendum:
        return summary_request, wrapped_handler
    if not summary_request.messages:
        return None
    last = summary_request.messages[-1]
    updated_last = HumanMessage(content=f'{last.content}{addendum}')
    focused_request = summary_request.override(messages=[*summary_request.messages[:-1], updated_last])
    tokens = middleware._count_tokens(focused_request.messages, focused_request.system_message, focused_request.tools)
    fitted = middleware._with_fitting_reply_limit(focused_request, tokens)
    if fitted is None or middleware._over_budget(fitted, tokens):
        return None
    return fitted, wrapped_handler


def _has_compactable_history(messages: Sequence[Any]) -> bool:
    """Проверить, что в сжимаемой части есть минимум два не-синтетических сообщения."""
    non_summary = 0
    for message in messages:
        additional = getattr(message, 'additional_kwargs', None)
        source = additional.get('lc_source') if isinstance(additional, Mapping) else None
        if source != 'summarization':
            non_summary += 1
            if non_summary >= _MIN_MANUAL_COMPACTABLE_MESSAGES:
                return True
    return False


def _mark_manual_request_applied(middleware: Any, request_id: str) -> None:
    """Запомнить `request_id` в ограниченном LRU-реестре уже обработанных сжатий."""
    with middleware._cache_lock:
        middleware._applied_manual_requests[request_id] = None
        middleware._applied_manual_requests.move_to_end(request_id)
        while len(middleware._applied_manual_requests) > _MAX_MANUAL_REQUEST_MARKS:
            middleware._applied_manual_requests.popitem(last=False)


def _is_manual_request_applied(middleware: Any, request_id: str, state: Mapping[str, Any]) -> bool:
    """Проверить повтор `request_id` в памяти middleware и в `_summarization_event`."""
    with middleware._cache_lock:
        if request_id in middleware._applied_manual_requests:
            return True
    previous_event = state.get(SUMMARIZATION_EVENT_KEY) if isinstance(state, Mapping) else None
    if isinstance(previous_event, Mapping):
        summary_message = previous_event.get('summary_message')
        additional = getattr(summary_message, 'additional_kwargs', None)
        if isinstance(additional, Mapping) and additional.get(MANUAL_COMPACTION_REQUEST_ID_KEY) == request_id:
            _mark_manual_request_applied(middleware, request_id)
            return True
    return False


def _manual_cutoff_index(middleware: Any, messages: list[Any]) -> int:
    """Выбрать безопасный cutoff ручного сжатия, всегда сохраняя текущий ход."""
    if len(messages) < _MIN_MANUAL_COMPACTABLE_MESSAGES + 1:
        return 0
    max_cutoff = len(messages) - 1
    auto_cutoff = middleware._determine_cutoff_index(messages)
    if auto_cutoff > 0:
        candidate = min(auto_cutoff, max_cutoff)
        safe = int(middleware._lc_helper._find_safe_cutoff_point(messages, candidate))
        if _has_compactable_history(messages[:safe]):
            return safe
    safe = int(middleware._lc_helper._find_safe_cutoff_point(messages, max_cutoff))
    return safe if _has_compactable_history(messages[:safe]) else 0


def _prepare_manual_compaction(
    middleware: Any,
    request: ModelRequest[Any],
    directive: ManualCompactionDirective,
) -> tuple[list[Any], list[Any], int, list[Any], list[Any]] | None:
    """Проверить дубль, безопасную границу и наличие сжимаемой истории."""
    if _is_manual_request_applied(middleware, directive.request_id, request.state):
        record_compaction_result(ManualCompactionOutcome(status='skipped_duplicate', request_id=directive.request_id))
        return None
    effective = middleware._get_effective_messages(request)
    if not is_safe_manual_compaction_boundary(effective):
        record_compaction_result(
            ManualCompactionOutcome(status='skipped_unsafe_boundary', request_id=directive.request_id)
        )
        return None
    total_tokens = middleware._count_tokens(effective, request.system_message, request.tools)
    truncated_messages, _ = middleware._truncate_args(effective, total_tokens)
    cutoff_index = _manual_cutoff_index(middleware, truncated_messages)
    if cutoff_index <= 0:
        record_compaction_result(
            ManualCompactionOutcome(status='skipped_short_history', request_id=directive.request_id)
        )
        return None
    messages_to_summarize, preserved_messages = middleware._partition_messages(truncated_messages, cutoff_index)
    return effective, truncated_messages, cutoff_index, messages_to_summarize, preserved_messages


def _build_manual_event(
    middleware: Any,
    request: ModelRequest[Any],
    *,
    summary: str,
    file_path: str | None,
    cutoff_index: int,
    request_id: str,
) -> tuple[list[Any], SummarizationEvent]:
    """Собрать `summary_message` с `request_id` и `SummarizationEvent`."""
    new_messages = middleware._build_new_messages_with_path(summary, file_path)
    summary_message = new_messages[0]
    additional = dict(getattr(summary_message, 'additional_kwargs', None) or {})
    additional[MANUAL_COMPACTION_REQUEST_ID_KEY] = request_id
    summary_message.additional_kwargs = additional
    previous_event = request.state.get(SUMMARIZATION_EVENT_KEY)
    state_messages = request.state.get('messages', [])
    state_cutoff_index = middleware._compute_state_cutoff(previous_event, cutoff_index, state_messages)
    new_event: SummarizationEvent = {
        'cutoff_index': state_cutoff_index,
        'cutoff_message_id': _cutoff_message_id(state_messages, state_cutoff_index),
        'summary_message': summary_message,
        'file_path': file_path,
        'created_at_index': len(request.messages),
    }
    return new_messages, new_event


def _record_manual_failure(middleware: Any, directive: ManualCompactionDirective, exc: Exception) -> None:
    """Зафиксировать сбой ручного сжатия без раскрытия фокуса в логах."""
    _log.warning(
        'ручное сжатие контекста не выполнено',
        extra={'event': 'manual_compaction_failed', 'error_type': type(exc).__name__},
    )
    _mark_manual_request_applied(middleware, directive.request_id)
    record_compaction_result(
        ManualCompactionOutcome(
            status='failed',
            request_id=directive.request_id,
            focus_applied=False,
            error_code=type(exc).__name__,
        )
    )


def _finalize_manual_response(
    middleware: Any,
    *,
    directive: ManualCompactionDirective,
    response: ModelResponse[Any],
    new_event: SummarizationEvent,
    session_id: str,
    new_state_tail: Any,
    compacted_count: int,
) -> ExtendedModelResponse[Any]:
    """Зафиксировать успех ручного сжатия и вернуть `ExtendedModelResponse`."""
    _mark_manual_request_applied(middleware, directive.request_id)
    record_compaction_result(
        ManualCompactionOutcome(
            status='compacted',
            request_id=directive.request_id,
            focus_applied=bool(directive.focus),
            messages_compacted=compacted_count,
        )
    )
    update: dict[str, Any] = {
        SUMMARIZATION_EVENT_KEY: new_event,
        SUMMARIZATION_SESSION_ID_KEY: session_id,
    }
    if new_state_tail:
        update['messages'] = list(new_state_tail)
    return ExtendedModelResponse(model_response=response, command=Command(update=update))


def try_manual_compaction(
    middleware: Any,
    request: ModelRequest[Any],
    handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    directive: ManualCompactionDirective,
) -> ExtendedModelResponse[Any] | None:
    """Выполнить ручное сжатие на безопасной границе хода (sync) с восстановлением."""
    prepared = _prepare_manual_compaction(middleware, request, directive)
    if prepared is None:
        return None
    effective, truncated_messages, cutoff_index, messages_to_summarize, preserved_messages = prepared
    backend = middleware._backend
    session_id, create = middleware._resolve_session_id(request.state)
    previous_focus = MANUAL_FOCUS_VAR.get()
    MANUAL_FOCUS_VAR.set(directive.focus)
    try:
        offloaded_media, _failed_media = middleware._offload_inline_media(backend, messages_to_summarize)
        file_path = middleware._offload_to_backend(backend, offloaded_media, session_id, create=create)
        with middleware._sharing_agent_call(request.override(messages=effective), handler, overflowed=False):
            summary = middleware._create_summary(offloaded_media)
    except GraphBubbleUp:
        raise
    except Exception as exc:  # noqa: BLE001 - сбой ручного сжатия не должен ломать ход
        _record_manual_failure(middleware, directive, exc)
        return None
    finally:
        MANUAL_FOCUS_VAR.set(previous_focus)

    new_messages, new_event = _build_manual_event(
        middleware,
        request,
        summary=summary,
        file_path=file_path,
        cutoff_index=cutoff_index,
        request_id=directive.request_id,
    )
    modified_messages = [*new_messages, *map(_drop_bound_reasoning, preserved_messages)]
    response, new_state_tail = middleware._call_with_budget(
        request.override(messages=modified_messages),
        handler,
        error=None,
        rejected=request.override(messages=truncated_messages),
    )
    return _finalize_manual_response(
        middleware,
        directive=directive,
        response=response,
        new_event=new_event,
        session_id=session_id,
        new_state_tail=new_state_tail,
        compacted_count=len(messages_to_summarize),
    )


async def atry_manual_compaction(
    middleware: Any,
    request: ModelRequest[Any],
    handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    directive: ManualCompactionDirective,
) -> ExtendedModelResponse[Any] | None:
    """Выполнить ручное сжатие на безопасной границе хода (async) с восстановлением."""
    prepared = _prepare_manual_compaction(middleware, request, directive)
    if prepared is None:
        return None
    effective, truncated_messages, cutoff_index, messages_to_summarize, preserved_messages = prepared
    total_tokens = middleware._count_tokens(effective, request.system_message, request.tools)
    await middleware._maybe_flush_memory(effective, total_tokens, force=True)
    backend = middleware._backend
    session_id, create = middleware._resolve_session_id(request.state)
    previous_focus = MANUAL_FOCUS_VAR.get()
    MANUAL_FOCUS_VAR.set(directive.focus)
    try:
        offloaded_media, _failed_media = await middleware._aoffload_inline_media(backend, messages_to_summarize)
        with middleware._sharing_agent_call(request.override(messages=effective), handler, overflowed=False):
            file_path, summary = await asyncio.gather(
                middleware._aoffload_to_backend(backend, offloaded_media, session_id, create=create),
                middleware._acreate_summary(offloaded_media),
            )
    except GraphBubbleUp:
        raise
    except Exception as exc:  # noqa: BLE001 - сбой ручного сжатия не должен ломать ход
        _record_manual_failure(middleware, directive, exc)
        return None
    finally:
        MANUAL_FOCUS_VAR.set(previous_focus)

    new_messages, new_event = _build_manual_event(
        middleware,
        request,
        summary=summary,
        file_path=file_path,
        cutoff_index=cutoff_index,
        request_id=directive.request_id,
    )
    modified_messages = [*new_messages, *map(_drop_bound_reasoning, preserved_messages)]
    response, new_state_tail = await middleware._acall_with_budget(
        request.override(messages=modified_messages),
        handler,
        error=None,
        rejected=request.override(messages=truncated_messages),
    )
    return _finalize_manual_response(
        middleware,
        directive=directive,
        response=response,
        new_event=new_event,
        session_id=session_id,
        new_state_tail=new_state_tail,
        compacted_count=len(messages_to_summarize),
    )
