"""Бюджет контекста: общий backend, суммаризация по профилю, context editing."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import deepagents
import pytest
from deepagents.backends import FilesystemBackend, StateBackend
from deepagents.middleware.summarization import compute_summarization_defaults
from langchain.agents.middleware import ClearToolUsesEdit
from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from pydantic import ValidationError

from src.agent_core import AgentCapabilities, AgentRuntimeConfig, AgentSpec, build_agent
from src.agent_core.agents import CapabilityDefaults, MiddlewareDependencies, build_main_middlewares, build_middlewares
from src.agent_core.agents.middlewares import create_context_editing_middleware
from src.agent_core.agents.middlewares.summarization import ContextEditSummarizationMiddleware
from src.agent_core.models import LLMConfig, LocalProviderProfile, get_chat_model, reset_model_cache
from src.agent_core.models.providers import build_ollama
from tests.unit.agent_core._fakes import ToolSupportingFakeModel

if TYPE_CHECKING:
    from pathlib import Path


def _model(*, max_input_tokens: int | None = None) -> ToolSupportingFakeModel:
    """Собрать детерминированную модель с опциональным профилем окна."""
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))
    if max_input_tokens is not None:
        model.profile = {'max_input_tokens': max_input_tokens}
    return model


def _middleware(stack: list[Any], name: str) -> Any:
    """Найти middleware по `.name` для проверки его настроек."""
    return next(item for item in stack if getattr(item, 'name', '') == name)


@pytest.mark.parametrize('max_input_tokens', [None, 8192])
@pytest.mark.parametrize('custom_backend', [False, True])
async def test_build_agent_shares_one_backend_between_middleware_and_graph(
    monkeypatch: pytest.MonkeyPatch,
    max_input_tokens: int | None,
    custom_backend: bool,
) -> None:
    """Суммаризатор и граф получают один и тот же backend (созданный или переданный спекой)."""
    # Arrange.
    captured: dict[str, Any] = {}
    real_create = deepagents.create_deep_agent

    def recording_create(*args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return real_create(*args, **kwargs)

    monkeypatch.setattr(deepagents, 'create_deep_agent', recording_create)
    expected_backend = StateBackend() if custom_backend else None
    spec = AgentSpec(
        name='context_budget_probe',
        system_prompt='Ты тестовый агент.',
        backend=expected_backend,
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            filesystem_mode='none',
            summarization=True,
            context_editing=True,
            model_call_limit=3,
            tool_call_limit=2,
        ),
    )

    # Act.
    await build_agent(spec, model=_model(max_input_tokens=max_input_tokens), tracing=False)

    # Assert.
    backend = captured['backend']
    assert backend is not None
    if expected_backend is not None:
        assert backend is expected_backend
    summarization = next(mw for mw in captured['middleware'] if getattr(mw, 'name', '') == 'SummarizationMiddleware')
    assert summarization._backend is backend


def test_summarization_uses_token_window_from_model_profile() -> None:
    """При профиле модели порог и удержание задаются токенами окна, аргументы укорачиваются."""
    # Arrange.
    model = _model(max_input_tokens=8192)
    caps = AgentCapabilities(
        todo_list=False,
        summarization=True,
        summarization_trigger=40,
        summarization_keep=20,
        summarization_truncate_args=True,
        context_editing=False,
    )

    # Act.
    stack = build_main_middlewares(
        caps,
        deps=MiddlewareDependencies(summarization_model=model),
        backend=StateBackend(),
        model=model,
    )

    # Assert.
    summary = _middleware(cast('list[Any]', stack), 'SummarizationMiddleware')
    assert summary._lc_helper.trigger == ('tokens', max(1, int(8192 * 0.8)))
    assert summary._lc_helper.keep == ('tokens', max(1, int(8192 * 0.15)))
    assert summary._truncate_args_trigger == ('tokens', max(1, int(8192 * 0.8)))
    assert summary._truncate_args_keep == ('tokens', max(1, int(8192 * 0.15)))
    assert summary._truncate_args_trigger[1] <= summary._lc_helper.trigger[1]
    assert summary._truncate_args_keep[1] <= summary._lc_helper.keep[1]
    defaults = compute_summarization_defaults(model)['truncate_args_settings']
    assert summary._max_arg_length == defaults.get('max_length', 2000)
    assert summary._truncation_text == defaults.get('truncation_text', '...(argument truncated)')

    old_ai = AIMessage(
        content='',
        tool_calls=[
            {
                'name': 'write_file',
                'args': {'file_path': '/notes.txt', 'content': 'x' * 5000},
                'id': 'call-write',
            }
        ],
    )
    messages: list[AnyMessage] = [old_ai, HumanMessage(content='recent')]
    truncate_at = summary._lc_helper.trigger[1]
    truncated_messages, modified = summary._truncate_args(messages, truncate_at)
    assert modified is True
    truncated_call = truncated_messages[0].tool_calls[0]
    assert len(truncated_call['args']['content']) < 5000
    assert truncated_call['args']['file_path'] == '/notes.txt'


def test_summarization_keeps_message_window_without_profile_and_honours_truncate_flag() -> None:
    """Без профиля действуют пороги в сообщениях; флаг отключает укорачивание аргументов."""
    # Arrange.
    model = _model(max_input_tokens=8192)
    caps = AgentCapabilities(
        todo_list=False,
        summarization=True,
        summarization_trigger=40,
        summarization_keep=20,
        summarization_truncate_args=False,
        context_editing=False,
    )
    no_profile_model = _model()
    no_profile_caps = AgentCapabilities(
        todo_list=False,
        summarization=True,
        summarization_trigger=40,
        summarization_keep=20,
        context_editing=False,
    )

    # Act.
    with_profile = build_main_middlewares(
        caps,
        deps=MiddlewareDependencies(summarization_model=model),
        backend=StateBackend(),
        model=model,
    )
    without_profile = build_main_middlewares(
        no_profile_caps,
        deps=MiddlewareDependencies(summarization_model=no_profile_model),
        backend=StateBackend(),
        model=no_profile_model,
    )

    # Assert.
    profile_summary = _middleware(cast('list[Any]', with_profile), 'SummarizationMiddleware')
    message_summary = _middleware(cast('list[Any]', without_profile), 'SummarizationMiddleware')
    assert profile_summary._truncate_args_trigger is None
    assert message_summary._lc_helper.trigger == ('messages', 40)
    assert message_summary._lc_helper.keep == ('messages', 20)


def test_summarization_requires_explicit_backend() -> None:
    """Без backend суммаризатор не собирается: второй StateBackend запрещён."""
    # Arrange.
    model = _model()
    caps = AgentCapabilities(todo_list=False, summarization=True, context_editing=False)

    # Act + Assert.
    with pytest.raises(ValueError, match='backend'):
        build_main_middlewares(
            caps,
            deps=MiddlewareDependencies(summarization_model=model),
            model=model,
        )

    # Dependencies backend тоже принимается как явный.
    backend = StateBackend()
    stack = build_main_middlewares(
        caps,
        deps=MiddlewareDependencies(summarization_model=model, backend=backend),
        model=model,
    )
    summary = _middleware(cast('list[Any]', stack), 'SummarizationMiddleware')
    assert summary._backend is backend


def test_context_editing_installed_after_summarization_and_before_hitl() -> None:
    """С профилем модели очистка результатов стоит после суммаризации и до HITL."""
    # Arrange.
    model = _model(max_input_tokens=8192)
    caps = AgentCapabilities(
        todo_list=False,
        summarization=True,
        context_editing=True,
        interrupt_on={'approval_tool': True},
    )

    # Act.
    stack = build_middlewares(
        caps,
        deps=MiddlewareDependencies(summarization_model=model),
        backend=StateBackend(),
        model=model,
        include_hitl_for_inspection=True,
    )

    # Assert.
    names = [str(getattr(item, 'name', None) or type(item).__name__) for item in stack]
    summary_index = names.index('SummarizationMiddleware')
    editing_index = names.index('ContextEditingMiddleware')
    hitl_index = names.index('HumanInTheLoopMiddleware')
    assert summary_index < editing_index < hitl_index
    editing = cast('Any', stack[editing_index])
    edit = editing.edits[0]
    assert isinstance(edit, ClearToolUsesEdit)
    assert edit.trigger == max(1, int(8192 * 0.55))
    assert edit.keep == 3
    assert edit.clear_tool_inputs is True
    assert tuple(edit.exclude_tools) == ('approval_tool',)


@pytest.mark.parametrize(
    ('max_input_tokens', 'enabled'),
    [(None, True), (8192, False)],
)
def test_context_editing_skipped_without_profile_or_when_disabled(
    max_input_tokens: int | None,
    enabled: bool,
) -> None:
    """Без профиля модели или при выключенном флаге очистка не добавляется."""
    # Arrange.
    model = _model(max_input_tokens=max_input_tokens)
    caps = AgentCapabilities(
        todo_list=False,
        summarization=False,
        context_editing=enabled,
    )

    # Act.
    stack = build_main_middlewares(
        caps,
        deps=MiddlewareDependencies(summarization_model=model),
        model=model,
    )

    # Assert.
    assert all(getattr(item, 'name', '') != 'ContextEditingMiddleware' for item in stack)


async def test_context_editing_preserves_excluded_hitl_tool_result() -> None:
    """Результат инструмента из `exclude_tools` не очищается, старые обычные — очищаются."""
    # Arrange.
    model = _model()
    middleware = create_context_editing_middleware(
        max_input_tokens=2,
        trigger_fraction=0.5,
        keep=1,
        exclude_tools=('approval_tool',),
    )
    ai_message = AIMessage(
        content='',
        tool_calls=[
            {'name': 'ordinary_tool', 'args': {}, 'id': 'call-1'},
            {'name': 'approval_tool', 'args': {}, 'id': 'call-2'},
            {'name': 'ordinary_tool', 'args': {}, 'id': 'call-3'},
        ],
    )
    messages: list[AnyMessage] = [
        ai_message,
        ToolMessage(content='first output', tool_call_id='call-1', name='ordinary_tool'),
        ToolMessage(content='approved payload', tool_call_id='call-2', name='approval_tool'),
        ToolMessage(content='latest output', tool_call_id='call-3', name='ordinary_tool'),
    ]
    request = ModelRequest(model=model, messages=messages)
    seen: list[Any] = []

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(edited.messages)
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act.
    await middleware.awrap_model_call(request, handler)

    # Assert.
    edited = seen[0]
    assert edited[1].content == '[cleared]'
    assert edited[1].response_metadata['context_editing']['cleared'] is True
    assert edited[2].content == 'approved payload'
    assert 'context_editing' not in edited[2].response_metadata
    assert edited[3].content == 'latest output'


def test_ollama_model_profile_carries_num_ctx() -> None:
    """`build_ollama` и кэш `get_chat_model` отдают профиль с `max_input_tokens`."""
    # Arrange.
    reset_model_cache()
    profile = LocalProviderProfile(model='qwen3:8b', num_ctx=16384)
    config = LLMConfig(default_provider='ollama', ollama=profile)

    try:
        # Act.
        direct = build_ollama(profile)
        cached = get_chat_model('ollama', config=config)
        again = get_chat_model('ollama', config=config)

        # Assert.
        assert direct.profile == {'max_input_tokens': 16384}
        assert cached.profile == {'max_input_tokens': 16384}
        assert again is cached
    finally:
        reset_model_cache()


def test_context_budget_capabilities_resolve_and_validate() -> None:
    """Новые поля приходят из runtime-дефолтов и валидируют окна суммаризации."""
    # Arrange.
    runtime = AgentRuntimeConfig(
        capabilities=CapabilityDefaults(
            summarization_trigger_fraction=0.8,
            summarization_keep_fraction=0.2,
            summarization_truncate_args=False,
            context_editing=False,
            context_editing_trigger_fraction=0.5,
            context_editing_keep=2,
            context_editing_clear_tool_inputs=False,
        )
    )

    # Act.
    resolved = AgentCapabilities().resolve_with_runtime(runtime)

    # Assert.
    assert resolved.summarization_trigger_fraction == 0.8
    assert resolved.summarization_keep_fraction == 0.2
    assert resolved.summarization_truncate_args is False
    assert resolved.context_editing is False
    assert resolved.context_editing_trigger_fraction == 0.5
    assert resolved.context_editing_keep == 2
    assert resolved.context_editing_clear_tool_inputs is False
    with pytest.raises(ValidationError):
        AgentCapabilities(summarization_trigger_fraction=0.2, summarization_keep_fraction=0.2)
    with pytest.raises(ValidationError):
        CapabilityDefaults(summarization_trigger_fraction=0.2, summarization_keep_fraction=0.25)
    with pytest.raises(ValidationError):
        AgentCapabilities(context_editing_keep=0)
    with pytest.raises(ValidationError):
        AgentCapabilities(context_editing_clear_tool_inputs='maybe')


def test_explicit_context_window_overrides_profile_and_uses_shared_counter() -> None:
    """Явное окно перекрывает профиль модели и задаёт токенные пороги обоих слоёв."""
    # Arrange.
    model = _model(max_input_tokens=8192)
    caps = AgentCapabilities(
        todo_list=False,
        summarization=True,
        summarization_truncate_args=True,
        context_editing=True,
    )

    # Act.
    stack = build_main_middlewares(
        caps,
        deps=MiddlewareDependencies(summarization_model=model),
        backend=StateBackend(),
        model=model,
        context_window=10000,
    )

    # Assert.
    summary = _middleware(cast('list[Any]', stack), 'SummarizationMiddleware')
    editing = _middleware(cast('list[Any]', stack), 'ContextEditingMiddleware')
    assert isinstance(summary, ContextEditSummarizationMiddleware)
    assert summary._lc_helper.trigger == ('tokens', 8000)
    assert summary._lc_helper.keep == ('tokens', 1500)
    assert summary._truncate_args_trigger == ('tokens', 8000)
    assert summary._truncate_args_keep == ('tokens', 1500)
    assert editing.edits[0].trigger == 5500
    assert summary.token_counter is editing.token_counter
    assert model.profile == {'max_input_tokens': 8192}


async def test_build_agent_uses_explicit_context_window_and_stores_it_on_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`build_agent(context_window=...)` прокидывает окно в middleware и в `AgentHandle`."""
    # Arrange.
    captured: dict[str, Any] = {}
    real_create = deepagents.create_deep_agent

    def recording_create(*args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return real_create(*args, **kwargs)

    monkeypatch.setattr(deepagents, 'create_deep_agent', recording_create)
    model = _model(max_input_tokens=4096)
    spec = AgentSpec(
        name='explicit_window_probe',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            filesystem_mode='none',
            summarization=True,
            context_editing=True,
        ),
    )

    # Act.
    handle = await build_agent(spec, model=model, tracing=False, context_window=12000)

    # Assert.
    assert handle.context_window == 12000
    summary = next(mw for mw in captured['middleware'] if getattr(mw, 'name', '') == 'SummarizationMiddleware')
    assert summary._lc_helper.trigger == ('tokens', 9600)
    assert summary._lc_helper.keep == ('tokens', 1800)


async def test_build_agent_falls_back_to_profile_context_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без явного окна handle и middleware используют `model.profile`."""
    # Arrange.
    captured: dict[str, Any] = {}
    real_create = deepagents.create_deep_agent

    def recording_create(*args: Any, **kwargs: Any) -> Any:
        captured.update(kwargs)
        return real_create(*args, **kwargs)

    monkeypatch.setattr(deepagents, 'create_deep_agent', recording_create)
    model = _model(max_input_tokens=4096)
    spec = AgentSpec(
        name='profile_window_probe',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            filesystem_mode='none',
            summarization=True,
            context_editing=True,
        ),
    )

    # Act.
    handle = await build_agent(spec, model=model, tracing=False)

    # Assert.
    assert handle.context_window == 4096
    summary = next(mw for mw in captured['middleware'] if getattr(mw, 'name', '') == 'SummarizationMiddleware')
    assert summary._lc_helper.trigger == ('tokens', max(1, int(4096 * 0.8)))


def test_summarization_falls_back_to_messages_without_profile_or_context_window() -> None:
    """Без окна модели суммаризация считает сообщения, а context editing не ставится."""
    # Arrange.
    model = _model()
    caps = AgentCapabilities(
        todo_list=False,
        summarization=True,
        summarization_trigger=40,
        summarization_keep=20,
        context_editing=True,
    )

    # Act.
    stack = build_main_middlewares(
        caps,
        deps=MiddlewareDependencies(summarization_model=model),
        backend=StateBackend(),
        model=model,
    )

    # Assert.
    summary = _middleware(cast('list[Any]', stack), 'SummarizationMiddleware')
    assert summary._lc_helper.trigger == ('messages', 40)
    assert summary._lc_helper.keep == ('messages', 20)
    assert summary._truncate_args_trigger is None
    assert all(getattr(item, 'name', '') != 'ContextEditingMiddleware' for item in stack)


def test_context_editing_excludes_interrupt_and_side_effect_tools() -> None:
    """Очистка не трогает HITL- и side-effect инструменты и делит token counter."""
    # Arrange.
    model = _model(max_input_tokens=10000)
    caps = AgentCapabilities(
        todo_list=False,
        summarization=True,
        context_editing=True,
        side_effect_tools=('execute', 'write_tool'),
        interrupt_on={'approve_tool': True},
    )

    # Act.
    stack = build_main_middlewares(
        caps,
        deps=MiddlewareDependencies(summarization_model=model),
        backend=StateBackend(),
        model=model,
    )

    # Assert.
    summary = _middleware(cast('list[Any]', stack), 'SummarizationMiddleware')
    editing = _middleware(cast('list[Any]', stack), 'ContextEditingMiddleware')
    edit = editing.edits[0]
    assert isinstance(edit, ClearToolUsesEdit)
    assert tuple(edit.exclude_tools) == ('approve_tool', 'execute', 'write_tool')
    assert edit.clear_tool_inputs is True
    assert summary.token_counter is editing.token_counter


def test_context_editing_respects_disabled_clear_tool_inputs_capability() -> None:
    """Capability `context_editing_clear_tool_inputs=False` доходит до `ClearToolUsesEdit`."""
    # Arrange.
    model = _model(max_input_tokens=10000)
    caps = AgentCapabilities(
        todo_list=False,
        summarization=False,
        context_editing=True,
        context_editing_clear_tool_inputs=False,
    )

    # Act.
    stack = build_main_middlewares(
        caps,
        deps=MiddlewareDependencies(summarization_model=model),
        model=model,
    )

    # Assert.
    editing = _middleware(cast('list[Any]', stack), 'ContextEditingMiddleware')
    assert editing.edits[0].clear_tool_inputs is False


@pytest.mark.parametrize('clear_tool_inputs', [True, False])
async def test_context_editing_clear_tool_inputs_controls_old_tool_call_args(clear_tool_inputs: bool) -> None:
    """Флаг очищает или сохраняет аргументы старого tool call вместе с его результатом."""
    # Arrange.
    model = _model()
    middleware = create_context_editing_middleware(
        max_input_tokens=2,
        trigger_fraction=0.5,
        keep=1,
        clear_tool_inputs=clear_tool_inputs,
    )
    ai_message = AIMessage(
        content='',
        tool_calls=[
            {'name': 'old_tool', 'args': {'payload': 'old-args'}, 'id': 'call-1'},
            {'name': 'new_tool', 'args': {'payload': 'new-args'}, 'id': 'call-2'},
        ],
    )
    messages: list[AnyMessage] = [
        ai_message,
        ToolMessage(content='old output', tool_call_id='call-1', name='old_tool'),
        ToolMessage(content='new output', tool_call_id='call-2', name='new_tool'),
    ]
    request = ModelRequest(model=model, messages=messages)
    seen: list[list[AnyMessage]] = []

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(edited.messages)
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act.
    await middleware.awrap_model_call(request, handler)

    # Assert.
    edited = seen[0]
    assert isinstance(edited[0], AIMessage)
    assert edited[1].content == '[cleared]'
    assert edited[2].content == 'new output'
    if clear_tool_inputs:
        assert edited[0].tool_calls[0]['args'] == {}
        assert edited[0].tool_calls[1]['args'] == {'payload': 'new-args'}
        assert edited[0].response_metadata['context_editing']['cleared_tool_inputs'] == ['call-1']
    else:
        assert edited[0].tool_calls[0]['args'] == {'payload': 'old-args'}
        assert 'context_editing' not in edited[0].response_metadata


async def test_context_editing_runs_before_summarization_and_skips_summary_when_fit() -> None:
    """Если очистка опускает запрос ниже порога, модель получает edited request без сжатия."""
    # Arrange.
    model = _model()
    caps = AgentCapabilities(
        todo_list=False,
        summarization=True,
        context_editing=True,
        context_editing_trigger_fraction=0.5,
        context_editing_keep=1,
        context_editing_clear_tool_inputs=True,
    )
    stack = build_main_middlewares(
        caps,
        deps=MiddlewareDependencies(summarization_model=model),
        backend=StateBackend(),
        model=model,
        context_window=1000,
    )
    summary = _middleware(cast('list[Any]', stack), 'SummarizationMiddleware')
    assert isinstance(summary, ContextEditSummarizationMiddleware)
    assert summary._lc_helper.trigger == ('tokens', 800)
    ai_message = AIMessage(
        content='',
        tool_calls=[
            {'name': 'old_tool', 'args': {'payload': 'old-args'}, 'id': 'call-1'},
            {'name': 'new_tool', 'args': {'payload': 'new-args'}, 'id': 'call-2'},
        ],
    )
    messages: list[AnyMessage] = [
        ai_message,
        ToolMessage(content='x' * 4000, tool_call_id='call-1', name='old_tool'),
        ToolMessage(content='y' * 100, tool_call_id='call-2', name='new_tool'),
    ]
    request = ModelRequest(model=model, messages=messages, state={'messages': messages})
    seen: list[list[AnyMessage]] = []

    async def async_handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(edited.messages)
        return ModelResponse(result=[AIMessage(content='ok')])

    sync_seen: list[list[AnyMessage]] = []

    def sync_handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        sync_seen.append(edited.messages)
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act.
    async_result = await summary.awrap_model_call(request, async_handler)
    sync_result = summary.wrap_model_call(request, sync_handler)

    # Assert.
    assert not isinstance(async_result, ExtendedModelResponse)
    assert not isinstance(sync_result, ExtendedModelResponse)
    edited = seen[0]
    assert isinstance(edited[0], AIMessage)
    assert len(seen) == 1
    assert edited[1].content == '[cleared]'
    assert edited[2].content == 'y' * 100
    assert edited[0].tool_calls[0]['args'] == {}
    assert sync_seen[0][1].content == '[cleared]'


async def test_edit_before_summarization_delegates_and_offloads_raw_history(tmp_path: Path) -> None:
    """Если после очистки порог всё ещё превышен, суммаризация получает сырую историю."""
    # Arrange.
    model = _model()
    caps = AgentCapabilities(
        todo_list=False,
        summarization=True,
        context_editing=True,
        summarization_truncate_args=False,
        context_editing_trigger_fraction=0.5,
        context_editing_keep=1,
        context_editing_clear_tool_inputs=True,
    )
    backend = FilesystemBackend(root_dir=tmp_path, virtual_mode=True)
    stack = build_main_middlewares(
        caps,
        deps=MiddlewareDependencies(summarization_model=model),
        backend=backend,
        model=model,
        context_window=1000,
    )
    summary = _middleware(cast('list[Any]', stack), 'SummarizationMiddleware')
    assert isinstance(summary, ContextEditSummarizationMiddleware)
    ai_message = AIMessage(
        content='',
        tool_calls=[
            {'name': 'old_tool', 'args': {}, 'id': 'call-1'},
            {'name': 'new_tool', 'args': {}, 'id': 'call-2'},
        ],
    )
    raw_tool_output = 'x' * 4000
    messages: list[AnyMessage] = [
        ai_message,
        ToolMessage(content=raw_tool_output, tool_call_id='call-1', name='old_tool'),
        ToolMessage(content='y' * 100, tool_call_id='call-2', name='new_tool'),
        HumanMessage(content='z' * 4000),
    ]
    request = ModelRequest(model=model, messages=messages, state={'messages': messages})
    seen: list[list[AnyMessage]] = []

    async def handler(edited: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(edited.messages)
        return ModelResponse(result=[AIMessage(content='ok')])

    # Act.
    result = await summary.awrap_model_call(request, handler)

    # Assert.
    assert isinstance(result, ExtendedModelResponse)
    assert result.command is not None
    event = result.command.update['_summarization_event']
    assert event['file_path'] is not None
    offloaded = (tmp_path / event['file_path'].lstrip('/')).read_text(encoding='utf-8')
    assert raw_tool_output in offloaded
    assert '[cleared]' not in offloaded
    assert len(seen) >= 2
