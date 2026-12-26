"""Tail mode, pre-compaction memoryFlush и опциональный prepare ahead."""

from __future__ import annotations

import asyncio
import contextvars
import logging
from typing import TYPE_CHECKING, Any, cast

import pytest
from deepagents.backends import FilesystemBackend, StateBackend
from deepagents.middleware import summarization as deepagents_summarization
from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from src.agent_core.agents import AgentCapabilities, MiddlewareDependencies, build_main_middlewares
from src.agent_core.agents.middlewares import (
    MemoryFlushRequest,
    create_summarization_middleware,
    summarization as summarization_module,
)
from src.agent_core.agents.middlewares.context_budget import (
    LEAN_TAIL_FALLBACK_TOKENS,
    lean_tail_token_limit,
)
from src.agent_core.agents.middlewares.summarization import ContextEditSummarizationMiddleware
from tests.unit.agent_core._fakes import ToolSupportingFakeModel

if TYPE_CHECKING:
    from collections.abc import Iterable


def _counting_counter(tokens_per_message: int) -> Any:
    """Счётчик токенов: фиксированное число токенов на сообщение."""

    def _count(messages: Iterable[Any], **kwargs: Any) -> int:
        del kwargs
        return tokens_per_message * len(list(messages))

    return _count


def _model(*, model_name: str = 'agent-probe', responses: Iterable[str] = ()) -> ToolSupportingFakeModel:
    return ToolSupportingFakeModel(
        messages=iter([AIMessage(content=text) for text in responses]),
        model_name=model_name,
    )


def _messages(count: int) -> list[Any]:
    return [
        HumanMessage(content=f'msg {index}', id=f'id-{index}')
        if index % 10 == 0
        else AIMessage(content=f'msg {index}', id=f'id-{index}')
        for index in range(count)
    ]


def _tail_middleware(
    *,
    tail_mode: str = 'lean',
    window: int = 200000,
    min_tail_user_messages: int = 2,
) -> ContextEditSummarizationMiddleware:
    middleware = create_summarization_middleware(
        _model(responses=()),
        backend=StateBackend(),
        trigger=('tokens', 160000),
        keep=('tokens', 30000),
        token_counter=_counting_counter(1000),
        context_window=window,
        tail_mode=cast('Any', tail_mode),
        min_tail_user_messages=min_tail_user_messages,
    )
    assert isinstance(middleware, ContextEditSummarizationMiddleware)
    return middleware


@pytest.mark.parametrize(
    ('window', 'expected'),
    [
        (None, LEAN_TAIL_FALLBACK_TOKENS),
        (4096, 4000),
        (128000, 4000),
        (200000, 5000),
        (320000, 8000),
        (1000000, 20000),
        (2000000, 20000),
    ],
)
def test_lean_tail_token_limit_clamps_fraction_and_fallback(window: int | None, expected: int) -> None:
    """Бюджет lean-хвоста: clamp(0.025*окно, 4000, 20000), без окна — fallback."""
    assert lean_tail_token_limit(window) == expected


def test_lean_tail_token_limit_rejects_non_positive_window() -> None:
    """Нулевое/отрицательное окно — ошибка конфигурации, а не молчаливый fallback."""
    with pytest.raises(ValueError, match='context_window'):
        lean_tail_token_limit(0)


def test_lean_cutoff_limits_tail_tokens_but_keeps_last_two_human_messages() -> None:
    """Lean ограничивает хвост токенами, но последние 2 HumanMessage важнее лимита."""
    # Arrange
    middleware = _tail_middleware()
    messages = _messages(200)
    messages[195] = HumanMessage(content='последний вопрос 1', id='human-195')
    messages[199] = HumanMessage(content='последний вопрос 2', id='human-199')

    # Act
    cutoff = middleware._determine_cutoff_index(messages)

    # Assert: base keep=30 сообщений дал бы 170; lean cap 5000 токенов = 5 сообщений,
    # но последние два HumanMessage на 195 и 199 удерживают cutoff на 195.
    assert cutoff == 195
    preserved = messages[cutoff:]
    assert [message.content for message in preserved if isinstance(message, HumanMessage)] == [
        'последний вопрос 1',
        'последний вопрос 2',
    ]
    assert middleware._tail_tokens(messages, cutoff) == 5000
    assert _tail_middleware(tail_mode='legacy')._determine_cutoff_index(messages) == 170


def test_lean_cutoff_does_not_expand_existing_keep_window() -> None:
    """Если keep уже меньше lean-бюджета, хвост не расширяется (keep не сломан)."""
    # Arrange
    middleware = create_summarization_middleware(
        _model(),
        backend=StateBackend(),
        trigger=('tokens', 800),
        keep=('tokens', 600),
        token_counter=_counting_counter(100),
        context_window=4096,
        tail_mode='lean',
    )
    assert isinstance(middleware, ContextEditSummarizationMiddleware)
    messages = _messages(100)
    messages[95] = HumanMessage(content='человек 95', id='human-95')
    messages[99] = HumanMessage(content='человек 99', id='human-99')

    # Act
    cutoff = middleware._determine_cutoff_index(messages)

    # Assert: base keep=6 сообщений => cutoff 94; lean cap=4000 токенов хвост не трогает.
    assert cutoff == 94
    assert middleware._tail_tokens(messages, cutoff) == 600


def test_lean_tools_stub_collapses_old_tool_results_and_preserves_media_and_fresh() -> None:
    """Старые ToolMessage хвоста — однострочный стаб с tool_name/status; свежие и media целы."""
    # Arrange
    middleware = _tail_middleware()
    tail: list[Any] = [
        HumanMessage(content='ход 1', id='h1'),
        AIMessage(content='', tool_calls=[{'name': 'old_tool', 'args': {}, 'id': 'old-call'}], id='a1'),
        ToolMessage(content='old result', tool_call_id='old-call', id='t-old'),
        ToolMessage(content='failed result', tool_call_id='old-fail', name='fail_tool', status='error', id='t-fail'),
        ToolMessage(
            content=[{'type': 'image', 'url': '/conversation_history/media/keep.png'}],
            tool_call_id='media-call',
            name='media_tool',
            id='t-media',
        ),
        ToolMessage(
            content=[{'type': 'text', 'text': 'see <image url="/conversation_history/media/x.png" />'}],
            tool_call_id='media-text-call',
            name='media_text_tool',
            id='t-media-text',
        ),
        HumanMessage(content='ход 2', id='h2'),
        AIMessage(content='', tool_calls=[{'name': 'fresh_tool', 'args': {}, 'id': 'fresh-call'}], id='a2'),
        ToolMessage(content='fresh result', tool_call_id='fresh-call', name='fresh_tool', id='t-fresh'),
    ]

    # Act
    _to_summarize, preserved = middleware._partition_messages(tail, 0)
    by_id = {message.id: message for message in preserved}

    # Assert
    assert by_id['t-old'].content == '[tool_result collapsed: old_tool status=ok]'
    assert by_id['t-fail'].content == '[tool_result collapsed: fail_tool status=error]'
    assert by_id['t-media'].content == [{'type': 'image', 'url': '/conversation_history/media/keep.png'}]
    assert by_id['t-media-text'].content == [
        {'type': 'text', 'text': 'see <image url="/conversation_history/media/x.png" />'}
    ]
    assert by_id['t-fresh'].content == 'fresh result'
    assert '\n' not in str(by_id['t-old'].content)


def test_legacy_tail_keeps_old_tool_results_and_default_keep() -> None:
    """`legacy` не стабит ToolMessage и сохраняет прежний cutoff по keep."""
    # Arrange
    middleware = _tail_middleware(tail_mode='legacy')
    messages = _messages(200)
    messages[195] = HumanMessage(content='человек 195', id='human-195')
    messages[199] = HumanMessage(content='человек 199', id='human-199')
    tail: list[Any] = [
        HumanMessage(content='ход', id='h1'),
        AIMessage(content='', tool_calls=[{'name': 'old_tool', 'args': {}, 'id': 'old-call'}], id='a1'),
        ToolMessage(content='old result', tool_call_id='old-call', name='old_tool', id='t-old'),
        HumanMessage(content='новый ход', id='h2'),
    ]

    # Act
    cutoff = middleware._determine_cutoff_index(messages)
    _to_summarize, preserved = middleware._partition_messages(tail, 0)

    # Assert
    assert cutoff == 170
    assert preserved[2].content == 'old result'


def test_context_editing_defaults_trigger_at_35_and_keep_three() -> None:
    """Дефолт очистки результатов: 35% окна, keep=3, HITL/side-effect исключены."""
    # Arrange
    model = _model()
    model.profile = {'max_input_tokens': 10000}
    caps = AgentCapabilities(todo_list=False, summarization=False, context_editing=True)

    # Act
    stack = build_main_middlewares(caps, deps=MiddlewareDependencies(), model=model)
    editing = next(item for item in stack if getattr(item, 'name', '') == 'ContextEditingMiddleware')

    # Assert
    edit = cast('Any', editing).edits[0]
    assert edit.trigger == 3500
    assert edit.keep == 3


def test_builder_wires_tail_flush_and_prepare_thresholds() -> None:
    """Builder доводит tail_mode, soft-порог flush и порог prepare до суммаризатора."""
    # Arrange
    model = _model()
    model.profile = {'max_input_tokens': 200000}
    port = _RecordingFlushPort()
    caps = AgentCapabilities(
        todo_list=False,
        summarization=True,
        context_editing=False,
        tail_mode='legacy',
        min_tail_user_messages=3,
        memory_flush_lead_fraction=0.05,
        prepare_ahead_enabled=True,
    )
    deps = MiddlewareDependencies(summarization_model=model, memory_flush=port)

    # Act
    stack = build_main_middlewares(caps, deps=deps, backend=StateBackend(), model=model)

    # Assert
    summary = next(cast('Any', item) for item in stack if getattr(item, 'name', '') == 'SummarizationMiddleware')
    trigger_tokens = int(200000 * 0.8)
    assert summary.tail_mode == 'legacy'
    assert summary._min_tail_user_messages == 3
    assert summary._memory_flush is port
    assert summary._memory_flush_trigger == ('tokens', int(200000 * 0.75))
    assert summary._prepare_ahead_enabled is True
    assert summary._prepare_ahead_threshold == ('tokens', int(trigger_tokens * 0.85))


def test_new_compaction_capability_defaults() -> None:
    """Новые поля `AgentCapabilities` имеют безопасные дефолты класса."""
    caps = AgentCapabilities()

    assert AgentCapabilities.model_fields['tail_mode'].default == 'lean'
    assert caps.min_tail_user_messages == 2
    assert caps.memory_flush_enabled is True
    assert caps.memory_flush_lead_fraction == 0.05
    assert caps.prepare_ahead_enabled is False
    assert AgentCapabilities().context_editing_trigger_fraction == 0.35
    assert AgentCapabilities().context_editing_keep == 3


class _RecordingFlushPort:
    """Порт memoryFlush, записывающий запросы и умеющий падать."""

    def __init__(self, *, fail: bool = False) -> None:
        self.requests: list[MemoryFlushRequest] = []
        self.fail = fail

    async def flush(self, request: MemoryFlushRequest) -> bool:
        self.requests.append(request)
        if self.fail:
            raise RuntimeError('sink down')
        return True


def _flush_middleware(
    *,
    port: Any,
    context_provider: Any,
    summary_model: Any | None = None,
    trigger: tuple[str, int] = ('tokens', 100),
    keep: tuple[str, int] = ('tokens', 20),
    memory_flush_trigger: tuple[str, int] | None = ('tokens', 75),
    memory_flush_enabled: bool = True,
) -> ContextEditSummarizationMiddleware:
    middleware = create_summarization_middleware(
        summary_model or _model(responses=()),
        backend=StateBackend(),
        trigger=cast('Any', trigger),
        keep=cast('Any', keep),
        token_counter=_counting_counter(10),
        context_window=200,
        memory_flush=port,
        memory_flush_enabled=memory_flush_enabled,
        memory_flush_trigger=cast('Any', memory_flush_trigger),
        context_provider=context_provider,
    )
    assert isinstance(middleware, ContextEditSummarizationMiddleware)
    return middleware


async def test_memory_flush_fires_once_per_run_below_compaction_trigger() -> None:
    """Flush срабатывает на soft-пороге один раз на run, не блокирует handler и не дублируется."""
    # Arrange
    port = _RecordingFlushPort()
    context: dict[str, Any] = {'user_id': 'u1', 'thread_id': 't1', 'run_id': 'run-1'}
    middleware = _flush_middleware(port=port, context_provider=lambda: context)
    messages: list[Any] = [
        HumanMessage(content='предпочтение пользователя: только remote', id='m0'),
        AIMessage(content='ok', id='m1'),
        HumanMessage(content='ещё факт сессии', id='m2'),
        AIMessage(content='ok', id='m3'),
        HumanMessage(content='свежий вопрос', id='m4'),
        AIMessage(content='ok', id='m5'),
        HumanMessage(content='последний вопрос', id='m6'),
        AIMessage(content='ok', id='m7'),
    ]
    request = ModelRequest(model=_model(), messages=messages, state={'messages': messages})

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act
    first = await middleware.awrap_model_call(request, handler)
    second = await middleware.awrap_model_call(request, handler)
    context['run_id'] = 'run-2'
    third = await middleware.awrap_model_call(request, handler)

    # Assert
    assert isinstance(first, ModelResponse)
    assert isinstance(second, ModelResponse)
    assert isinstance(third, ModelResponse)
    assert len(port.requests) == 2
    flush = port.requests[0]
    assert flush.user_id == 'u1'
    assert flush.thread_id == 't1'
    assert flush.run_id == 'run-1'
    assert 'предпочтение пользователя: только remote' in flush.note
    assert 'run=run-1' in flush.note
    assert port.requests[1].run_id == 'run-2'


async def test_memory_flush_disabled_or_missing_owner_is_noop() -> None:
    """Выключенный flush и отсутствие user_id не вызывают порт и не ломают ход."""
    # Arrange
    port = _RecordingFlushPort()
    context: dict[str, Any] = {'run_id': 'run-1'}
    disabled = _flush_middleware(
        port=port,
        context_provider=lambda: context,
        memory_flush_enabled=False,
    )
    without_owner = _flush_middleware(port=port, context_provider=lambda: context)
    messages: list[Any] = [
        HumanMessage(content='вопрос', id='m0'),
        AIMessage(content='ok', id='m1'),
    ]
    request = ModelRequest(model=_model(), messages=messages, state={'messages': messages})

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act
    await disabled.awrap_model_call(request, handler)
    context['user_id'] = ''
    await without_owner.awrap_model_call(request, handler)

    # Assert
    assert port.requests == []


async def test_memory_flush_error_is_warning_without_note_and_run_continues(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка порта даёт WARNING без текста заметки, ход продолжается, повтора нет."""
    # Arrange
    port = _RecordingFlushPort(fail=True)
    context = {'user_id': 'u1', 'thread_id': 't1', 'run_id': 'run-1'}
    middleware = _flush_middleware(port=port, context_provider=lambda: context)
    private_note = 'секретный факт пользователя'
    messages: list[Any] = [
        HumanMessage(content=private_note, id='m0'),
        AIMessage(content='ok', id='m1'),
        HumanMessage(content='вопрос 2', id='m2'),
        AIMessage(content='ok', id='m3'),
        HumanMessage(content='вопрос 3', id='m4'),
        AIMessage(content='ok', id='m5'),
        HumanMessage(content='вопрос 4', id='m6'),
        AIMessage(content='ok', id='m7'),
    ]
    request = ModelRequest(model=_model(), messages=messages, state={'messages': messages})

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act
    with caplog.at_level(logging.WARNING):
        first = await middleware.awrap_model_call(request, handler)
        second = await middleware.awrap_model_call(request, handler)

    # Assert
    assert isinstance(first, ModelResponse)
    assert isinstance(second, ModelResponse)
    assert len(port.requests) == 1
    warnings = [record for record in caplog.records if getattr(record, 'event', None) == 'memory_flush_failed']
    assert warnings
    assert private_note not in caplog.text
    assert getattr(warnings[0], 'error_type', None) == 'RuntimeError'


async def test_memory_flush_error_still_allows_compaction_and_keeps_messages(tmp_path: Any) -> None:
    """Сбой flush не отменяет суммаризацию и не теряет сообщения хвоста."""
    # Arrange
    port = _RecordingFlushPort(fail=True)
    context = {'user_id': 'u1', 'thread_id': 't1', 'run_id': 'run-1'}
    summary_model = _model(model_name='summary-probe', responses=('LLM summary',))
    agent_model = _model()
    middleware = create_summarization_middleware(
        summary_model,
        backend=FilesystemBackend(root_dir=tmp_path, virtual_mode=True),
        trigger=('messages', 3),
        keep=('messages', 1),
        token_counter=_counting_counter(10),
        context_window=200,
        memory_flush=port,
        memory_flush_trigger=('messages', 2),
        context_provider=lambda: context,
    )
    messages: list[Any] = [
        HumanMessage(content='цель', id='h0'),
        AIMessage(content='шаг', id='a0'),
        HumanMessage(content='уточнение', id='h1'),
        AIMessage(content='готово', id='a1'),
    ]
    request = ModelRequest(model=agent_model, messages=messages, state={'messages': messages})
    seen: list[list[Any]] = []

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(list(edited.messages))
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act
    result = await middleware.awrap_model_call(request, handler)

    # Assert
    assert isinstance(result, ExtendedModelResponse)
    assert len(port.requests) == 1
    sent = seen[-1]
    assert any(isinstance(message, HumanMessage) and message.content == 'уточнение' for message in sent)
    assert any(isinstance(message, AIMessage) and message.content == 'готово' for message in sent)
    assert any(
        isinstance(message, HumanMessage) and message.additional_kwargs.get('lc_source') == 'summarization'
        for message in sent
    )


async def test_memory_flush_empty_note_does_not_consume_once_slot() -> None:
    """Пустая заметка не помечает run; следующий непустой проход делает flush."""
    # Arrange
    port = _RecordingFlushPort()
    context = {'user_id': 'u1', 'thread_id': 't1', 'run_id': 'run-1'}
    middleware = _flush_middleware(port=port, context_provider=lambda: context)
    only_tools: list[Any] = [
        ToolMessage(content=f'plain result {index}', tool_call_id=f'call-{index}', name='tool', id=f't-{index}')
        for index in range(8)
    ]
    tools_request = ModelRequest(model=_model(), messages=only_tools, state={'messages': only_tools})
    mixed: list[Any] = [
        HumanMessage(content='предпочтение: гибридный формат', id='h0'),
        AIMessage(content='принято', id='a0'),
        HumanMessage(content='уточнение', id='h1'),
        AIMessage(content='ok', id='a1'),
        HumanMessage(content='вопрос', id='h2'),
        AIMessage(content='ok', id='a2'),
        HumanMessage(content='финал', id='h3'),
        AIMessage(content='ok', id='a3'),
    ]
    mixed_request = ModelRequest(model=_model(), messages=mixed, state={'messages': mixed})

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act: пустой проход (только tool-сообщения) → пустой note, слот не помечен.
    await middleware.awrap_model_call(tools_request, handler)
    assert port.requests == []
    assert middleware._flush_marks == {}
    # Второй проход с человеческим сообщением в том же run → flush срабатывает.
    await middleware.awrap_model_call(mixed_request, handler)
    await middleware.awrap_model_call(mixed_request, handler)

    # Assert
    assert len(port.requests) == 1
    assert 'предпочтение: гибридный формат' in port.requests[0].note
    assert port.requests[0].run_id == 'run-1'


class _FailingSummaryModel(ToolSupportingFakeModel):
    """Модель-суммаризатор, всегда падающая при генерации."""

    def _generate(self, *args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise RuntimeError('summary backend down')


async def _drain_prepare(middleware: ContextEditSummarizationMiddleware) -> None:
    """Дождаться фоновых задач prepare ahead и их done-callback'ов."""
    for _ in range(5):
        tasks = list(middleware._prepare_tasks)
        if not tasks:
            return
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.sleep(0)


def _prepare_middleware(
    summary_model: Any,
    *,
    context_provider: Any,
    prepare_ahead_enabled: bool = True,
) -> ContextEditSummarizationMiddleware:
    middleware = create_summarization_middleware(
        summary_model,
        backend=StateBackend(),
        trigger=('messages', 100),
        keep=('messages', 10),
        context_window=200000,
        prepare_ahead_enabled=prepare_ahead_enabled,
        context_provider=context_provider,
    )
    assert isinstance(middleware, ContextEditSummarizationMiddleware)
    return middleware


async def test_prepare_ahead_disabled_by_default_does_not_call_or_store() -> None:
    """При выключенном флаге черновик не готовится даже на пороге 0.85*trigger."""
    # Arrange
    summary_model = _model(model_name='summary-probe', responses=('draft summary',))
    middleware = _prepare_middleware(
        summary_model,
        context_provider=lambda: {'user_id': 'u1', 'thread_id': 't1'},
        prepare_ahead_enabled=False,
    )
    messages = _messages(85)
    request = ModelRequest(model=_model(), messages=messages, state={'messages': messages})

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act
    await middleware.awrap_model_call(request, handler)
    await _drain_prepare(middleware)

    # Assert
    assert middleware._prepare_entries == {}
    assert middleware._prepare_tasks == set()


async def test_prepare_ahead_prepares_draft_and_reuses_it_for_unchanged_range() -> None:
    """На 0.85*trigger черновик готовится фоново и применяется при том же диапазоне."""
    # Arrange
    summary_model = _model(model_name='summary-probe', responses=('draft summary',))
    middleware = _prepare_middleware(
        summary_model,
        context_provider=lambda: {'user_id': 'u1', 'thread_id': 't1'},
    )
    messages = _messages(85)
    request = ModelRequest(model=_model(), messages=messages, state={'messages': messages})

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act
    await middleware.awrap_model_call(request, handler)
    await _drain_prepare(middleware)
    prefix = messages[: middleware._determine_cutoff_index(messages)]
    reused = await middleware._acreate_summary(prefix)

    # Assert
    assert len(prefix) > 0
    assert reused.count('[ANCHOR_INDEX]') == 1
    assert '[SESSION_SUMMARY]' in reused
    assert 'draft summary' in reused
    assert middleware._prepare_entries == {}


@pytest.mark.parametrize('stale_kind', ['length', 'last_id', 'middle_content', 'middle_swap'])
async def test_prepare_ahead_stale_draft_is_ignored(stale_kind: str) -> None:
    """Черновик игнорируется, если изменились длина, id или содержимое/порядок в середине."""
    # Arrange
    summary_model = _model(model_name='summary-probe', responses=('draft summary', 'fresh summary'))
    middleware = _prepare_middleware(
        summary_model,
        context_provider=lambda: {'user_id': 'u1', 'thread_id': 't1'},
    )
    messages = _messages(85)
    request = ModelRequest(model=_model(), messages=messages, state={'messages': messages})

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        return ModelResponse(result=[AIMessage(content='ok')])

    await middleware.awrap_model_call(request, handler)
    await _drain_prepare(middleware)
    prefix = messages[: middleware._determine_cutoff_index(messages)]
    if stale_kind == 'length':
        stale_prefix = prefix[:-1]
    elif stale_kind == 'last_id':
        stale_prefix = [*prefix[:-1], HumanMessage(content='изменено', id='id-changed')]
    else:
        mutated = list(prefix)
        middle = len(mutated) // 2
        if stale_kind == 'middle_content':
            mutated[middle] = HumanMessage(content='изменено в середине', id=mutated[middle].id)
        else:
            mutated[middle - 1], mutated[middle] = mutated[middle], mutated[middle - 1]
        stale_prefix = mutated

    # Act
    result = await middleware._acreate_summary(stale_prefix)

    # Assert
    assert 'fresh summary' in result
    assert 'draft summary' not in result


async def test_prepare_ahead_error_is_logged_and_not_retried_for_same_range(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка фонового черновика не роняет ход и не повторяется для того же диапазона."""
    # Arrange
    failing = _FailingSummaryModel(messages=iter(()), model_name='summary-probe')
    middleware = _prepare_middleware(
        failing,
        context_provider=lambda: {'user_id': 'u1', 'thread_id': 't1'},
    )
    messages = _messages(85)
    request = ModelRequest(model=_model(), messages=messages, state={'messages': messages})

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act
    with caplog.at_level(logging.WARNING):
        first = await middleware.awrap_model_call(request, handler)
        await _drain_prepare(middleware)
        second = await middleware.awrap_model_call(request, handler)
        await _drain_prepare(middleware)

    # Assert
    assert isinstance(first, ModelResponse)
    assert isinstance(second, ModelResponse)
    assert middleware._prepare_entries[('u1', 't1')].status == 'failed'
    assert middleware._prepare_tasks == set()
    assert any(getattr(record, 'event', None) == 'prepare_ahead_failed' for record in caplog.records)


async def test_prepare_ahead_task_does_not_inherit_parent_contextvars() -> None:
    """Фоновая задача работает в чистом contextvars.Context без `_AGENT_CALL`/родительских значений."""
    # Arrange
    probe: contextvars.ContextVar[Any] = contextvars.ContextVar('prepare_ahead_probe', default=None)
    captured: list[tuple[Any, Any]] = []

    class _CapturingSummaryModel(ToolSupportingFakeModel):
        async def _agenerate(
            self,
            messages: Any,
            stop: Any = None,
            run_manager: Any = None,
            **kwargs: Any,
        ) -> ChatResult:
            del messages, stop, run_manager, kwargs
            captured.append((probe.get(), deepagents_summarization._AGENT_CALL.get()))
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content='draft summary'))])

    middleware = _prepare_middleware(
        _CapturingSummaryModel(messages=iter(()), model_name='summary-probe'),
        context_provider=lambda: {'user_id': 'u1', 'thread_id': 't1'},
    )
    messages = _messages(85)
    request = ModelRequest(model=_model(), messages=messages, state={'messages': messages})

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        return ModelResponse(result=[AIMessage(content='ok')])

    probe_token = probe.set('parent-sentinel')
    agent_call_token = deepagents_summarization._AGENT_CALL.set(
        cast('Any', ('agent-request-sentinel', lambda _request: None))
    )
    try:
        # Act
        await middleware.awrap_model_call(request, handler)
        await _drain_prepare(middleware)
    finally:
        deepagents_summarization._AGENT_CALL.reset(agent_call_token)
        probe.reset(probe_token)

    # Assert
    assert captured == [(None, None)]
    assert middleware._prepare_entries[('u1', 't1')].status == 'ready'


async def test_prepare_ahead_tasks_are_bounded_and_cancelled_on_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Лимит одновременных задач соблюдается, а cancel_prepare_ahead снимает pending и задачу."""
    # Arrange
    monkeypatch.setattr(summarization_module, '_MAX_PREPARE_AHEAD_TASKS', 1)
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def _blocking_prepare(user_id: str, thread_id: str, fingerprint: str, prefix: list[Any]) -> None:
        del user_id, thread_id, fingerprint, prefix
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    context: dict[str, Any] = {'user_id': 'u1', 'thread_id': 't1'}
    middleware = _prepare_middleware(
        _model(model_name='summary-probe', responses=()),
        context_provider=lambda: context,
    )
    monkeypatch.setattr(middleware, '_prepare_ahead', _blocking_prepare)
    messages = _messages(85)
    request = ModelRequest(model=_model(), messages=messages, state={'messages': messages})

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act: первая задача занимает единственный слот и остаётся pending.
    await middleware.awrap_model_call(request, handler)
    await asyncio.wait_for(started.wait(), timeout=1.0)
    context['thread_id'] = 't2'
    await middleware.awrap_model_call(request, handler)

    # Assert: второй тред не получил ни задачи, ни pending-записи.
    assert len(middleware._prepare_tasks) == 1
    assert ('u1', 't1') in middleware._prepare_entries
    assert ('u1', 't2') not in middleware._prepare_entries

    # Act: cleanup отменяет задачу и убирает pending.
    middleware.cancel_prepare_ahead()
    await _drain_prepare(middleware)

    # Assert
    assert cancelled.is_set()
    assert middleware._prepare_tasks == set()
    assert middleware._prepare_entries == {}


async def test_prepare_ahead_not_triggered_below_85_percent_threshold() -> None:
    """До 0.85*trigger фоновая подготовка не запускается."""
    # Arrange
    summary_model = _model(model_name='summary-probe', responses=('draft summary',))
    middleware = _prepare_middleware(
        summary_model,
        context_provider=lambda: {'user_id': 'u1', 'thread_id': 't1'},
    )
    messages = _messages(84)
    request = ModelRequest(model=_model(), messages=messages, state={'messages': messages})

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act
    await middleware.awrap_model_call(request, handler)

    # Assert
    assert middleware._prepare_entries == {}
    assert middleware._prepare_tasks == set()


async def test_prepare_ahead_isolated_between_users_and_threads() -> None:
    """Черновик одного пользователя/треда не используется другим владельцем или тредом."""
    # Arrange
    summary_model = _model(model_name='summary-probe', responses=('draft summary', 'other user', 'other thread'))
    context: dict[str, Any] = {'user_id': 'u1', 'thread_id': 't1'}
    middleware = _prepare_middleware(summary_model, context_provider=lambda: context)
    messages = _messages(85)
    request = ModelRequest(model=_model(), messages=messages, state={'messages': messages})

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        return ModelResponse(result=[AIMessage(content='ok')])

    await middleware.awrap_model_call(request, handler)
    await _drain_prepare(middleware)
    prefix = messages[: middleware._determine_cutoff_index(messages)]

    # Act
    context.update({'user_id': 'u2', 'thread_id': 't1'})
    other_user = await middleware._acreate_summary(prefix)
    context.update({'user_id': 'u1', 'thread_id': 't2'})
    other_thread = await middleware._acreate_summary(prefix)
    context.update({'user_id': 'u1', 'thread_id': 't1'})
    owner = await middleware._acreate_summary(prefix)

    # Assert
    assert 'other user' in other_user
    assert 'other thread' in other_thread
    assert 'draft summary' in owner


def test_prepare_ahead_cache_is_bounded_lru(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Кэш черновиков ограничен LRU по `(user_id, thread_id)` и вытесняет старые треды."""
    # Arrange
    monkeypatch.setattr(summarization_module, '_MAX_PREPARE_AHEAD_ENTRIES', 2)
    middleware = _prepare_middleware(
        _model(model_name='summary-probe', responses=()),
        context_provider=lambda: {'user_id': 'u1', 'thread_id': 't1'},
    )
    fingerprint = 'fp'

    # Act
    for thread_id in ('t1', 't2', 't3'):
        assert middleware._mark_prepare_pending('u1', thread_id, fingerprint)
        middleware._finish_prepare('u1', thread_id, fingerprint, status='ready', text=f'draft {thread_id}')

    # Assert
    assert len(middleware._prepare_entries) == 2
    assert ('u1', 't1') not in middleware._prepare_entries
    assert ('u1', 't2') in middleware._prepare_entries
    assert ('u1', 't3') in middleware._prepare_entries
