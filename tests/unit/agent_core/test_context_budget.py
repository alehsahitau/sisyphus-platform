"""Бюджет контекста: общий backend, суммаризация по профилю, context editing."""

from __future__ import annotations

from typing import Any, cast

import deepagents
import pytest
from deepagents.backends import StateBackend
from deepagents.middleware.summarization import compute_summarization_defaults
from langchain.agents.middleware import ClearToolUsesEdit
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from pydantic import ValidationError

from src.agent_core import AgentCapabilities, AgentRuntimeConfig, AgentSpec, build_agent
from src.agent_core.agents import CapabilityDefaults, MiddlewareDependencies, build_main_middlewares, build_middlewares
from src.agent_core.agents.middlewares import create_context_editing_middleware
from src.agent_core.models import LLMConfig, LocalProviderProfile, get_chat_model, reset_model_cache
from src.agent_core.models.providers import build_ollama
from tests.unit.agent_core._fakes import ToolSupportingFakeModel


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


def test_summarization_uses_fractions_from_model_profile() -> None:
    """При профиле модели порог и удержание считаются долями, аргументы укорачиваются."""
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
    assert summary._lc_helper.trigger == ('fraction', 0.75)
    assert summary._lc_helper.keep == ('fraction', 0.15)
    assert summary._truncate_args_trigger == ('fraction', 0.75)
    assert summary._truncate_args_keep == ('fraction', 0.15)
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
    truncate_at = int(8192 * summary._lc_helper.trigger[1])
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
    with pytest.raises(ValidationError):
        AgentCapabilities(summarization_trigger_fraction=0.2, summarization_keep_fraction=0.2)
    with pytest.raises(ValidationError):
        CapabilityDefaults(summarization_trigger_fraction=0.2, summarization_keep_fraction=0.25)
    with pytest.raises(ValidationError):
        AgentCapabilities(context_editing_keep=0)
