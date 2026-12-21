"""Тесты middleware/composition root (часть старого монолита)."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from deepagents.backends import StateBackend
from langchain_core.messages import AIMessage, ToolMessage

from src.agent_core.agents import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    CapabilityDefaults,
    MiddlewareDependencies,
    SubAgentSpec,
    build_agent,
    build_main_middlewares,
    build_reviewer_middlewares,
    create_human_in_the_loop_middleware,
    create_subagent_middleware,
    create_tool_error_middleware,
    create_tool_retry_middleware,
    middleware_names,
)
from src.agent_core.agents.middlewares._retry_compat import (
    calculate_delay,
    default_retry_on,
    retry_tool_on,
    should_retry_exception,
)
from tests.unit.agent_core._middleware_helpers import _FakeChatModel, _StubToolRequest


async def test_composition_root_wires_dependencies_and_builds_deep_agent() -> None:
    """Проверить сквозную сборку через `build_agent` и замену по `.name` в `create_deep_agent`."""
    models_by_provider = {
        'ollama': _FakeChatModel(
            messages=iter([AIMessage(content='ответ от композиции')]),
            model_name='qwen3:8b',
            provider_label='ollama',
        ),
        'vllm': _FakeChatModel(
            messages=iter([AIMessage(content='резерв vllm')]),
            model_name='Qwen/Qwen3-8B',
            provider_label='openai',
        ),
    }

    reviewer_sub = SubAgentSpec(
        name='reviewer',
        description='Аудитор рекомендаций.',
        system_prompt='Проверяй факты.',
        middleware_profile='reviewer',
        model_params={'model': 'qwen3:8b'},
    )
    spec = AgentSpec(
        name='workspace_orchestrator',
        system_prompt='Ты главный консультант.',
        provider='ollama',
        capabilities=AgentCapabilities(
            todo_list=True,
            summarization=True,
            summarization_trigger=40,
            summarization_keep=10,
            fallback_providers=('vllm',),
            subagents=(reviewer_sub,),
            subagent_mode='native',
        ),
    )

    deps = MiddlewareDependencies(
        summarization_model=models_by_provider['ollama'],
        fallback_models=(models_by_provider['vllm'],),
        primary_provider='ollama',
        fallback_providers=('vllm',),
        allow_external_fallback=True,
    )
    handle = await build_agent(spec, model=models_by_provider['ollama'], deps=deps, tracing=False)
    assert handle.name == 'workspace_orchestrator'
    assert handle.subagents == ('reviewer',)
    assert 'ModelFallbackMiddleware' in handle.middleware
    assert 'SummarizationMiddleware' in handle.middleware
    assert 'ToolErrorMiddleware' in handle.middleware
    assert 'ToolRetryMiddleware' in handle.middleware

    answer = await handle.atext('Оцени задачу', session_id='comp-1', user_id='u-1')
    assert answer == 'ответ от композиции'


async def test_deepagents_name_replacement_for_subagent_and_hitl_overrides() -> None:
    """Проверить замену встроенных `SubAgentMiddleware` и `HumanInTheLoopMiddleware` по `.name` в `deepagents>=0.7`."""
    fake_m = _FakeChatModel(
        messages=iter([AIMessage(content='готово с кастомным SubAgentMiddleware')]),
        model_name='qwen3:8b',
        provider_label='ollama',
    )
    custom_sub_mw = create_subagent_middleware(
        backend=StateBackend(),
        subagents=[
            {
                'name': 'audit_worker',
                'description': 'Аудитор данных',
                'system_prompt': 'Ты аудитор.',
                'model': fake_m,
                'tools': [],
                'middleware': build_reviewer_middlewares(),
            }
        ],
        task_description='Кастомное описание инструмента делегирования task.',
    )
    custom_hitl_mw = create_human_in_the_loop_middleware({'write_file': True})

    deps = MiddlewareDependencies(
        summarization_model=fake_m,
        custom_subagent_middleware=custom_sub_mw,
        custom_hitl_middleware=custom_hitl_mw,
    )
    caps = AgentCapabilities(
        todo_list=True,
        summarization=True,
        summarization_trigger=30,
        summarization_keep=10,
        interrupt_on={'write_file': True},
    )
    stack = build_main_middlewares(caps, deps=deps, backend=StateBackend())
    names = middleware_names(stack)

    # Оба переопределения по .name присутствуют ровно по одному разу и будут подставлены
    # create_deep_agent на место встроенных слотов:
    assert names.count('SubAgentMiddleware') == 1
    assert names.count('HumanInTheLoopMiddleware') == 1
    assert names.count('SummarizationMiddleware') == 1


def test_repository_defaults_enable_windowing() -> None:
    """Дефолты репозитория задают окно 40/20, а не бесконечный контекст."""
    config = Path(__file__).resolve().parents[3] / 'config' / 'agents.toml'
    data = tomllib.loads(config.read_text(encoding='utf-8'))
    caps = data['capabilities']
    assert caps['summarization'] is True
    assert caps['summarization_trigger'] == 40
    assert caps['summarization_keep'] == 20


def test_capabilities_take_defaults_from_runtime_config() -> None:
    """`[capabilities]` из `config/agents.toml` реально применяется к спеке."""
    runtime = AgentRuntimeConfig(
        capabilities=CapabilityDefaults(model_call_limit=7, max_total_tokens=1234, max_wall_clock_sec=42.0)
    )

    resolved = AgentCapabilities().resolve_with_runtime(runtime)

    assert resolved.model_call_limit == 7
    assert resolved.max_total_tokens == 1234
    assert resolved.max_wall_clock_sec == 42.0


def test_explicit_capability_wins_over_runtime_default() -> None:
    """Явно заданное в спеке значение не перетирается дефолтом runtime."""
    runtime = AgentRuntimeConfig(capabilities=CapabilityDefaults(model_call_limit=7, max_total_tokens=1234))
    caps = AgentCapabilities(model_call_limit=3)

    resolved = caps.resolve_with_runtime(runtime)

    assert resolved.model_call_limit == 3
    assert resolved.max_total_tokens == 1234


def test_retry_compat_helpers_match_langchain_contract() -> None:
    """Локальные retry-утилиты повторяют семантику LangChain 1.4."""
    assert default_retry_on(RuntimeError('boom')) is True
    assert default_retry_on(KeyboardInterrupt()) is False
    assert should_retry_exception(RuntimeError('boom'), (ValueError,)) is False
    assert should_retry_exception(ValueError('bad'), (ValueError,)) is True
    assert should_retry_exception(RuntimeError('boom'), lambda exc: isinstance(exc, RuntimeError)) is True

    assert calculate_delay(0, backoff_factor=2.0, initial_delay=0.5, max_delay=10.0, jitter=False) == 0.5
    assert calculate_delay(2, backoff_factor=2.0, initial_delay=0.5, max_delay=10.0, jitter=False) == 2.0
    assert calculate_delay(10, backoff_factor=2.0, initial_delay=0.5, max_delay=3.0, jitter=False) == 3.0
    assert retry_tool_on(ConnectionError('network')) is True
    assert retry_tool_on(ValueError('bad args')) is False


async def test_terminal_tool_error_is_not_retried() -> None:
    """Невалидные аргументы — терминальная ошибка: одна попытка, без повторов."""
    retry_mw = create_tool_retry_middleware(
        max_retries=3,
        initial_delay=0.0,
        backoff_factor=0.0,
        jitter=False,
    )
    request = _StubToolRequest(tool_call={'name': 'search_public_web', 'args': {}, 'id': 'call-bad'})
    attempts = 0

    async def _fail(_request: Any) -> ToolMessage:
        nonlocal attempts
        attempts += 1
        raise ValueError('required field is missing')

    error_mw = create_tool_error_middleware(mask_errors=True)

    async def _inner(r: Any) -> Any:
        return await retry_mw.awrap_tool_call(r, _fail)

    result = await error_mw.awrap_tool_call(request, _inner)  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest

    assert attempts == 1
    assert isinstance(result, ToolMessage)
    assert result.status == 'error'
    assert 'required field is missing' in str(result.content)
