"""Prompt caching middleware: провайдеры, system/tools, ключ OpenAI и fail-open."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import deepagents.graph as deepagents_graph
import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.tools import BaseTool, tool

from src.agent_core.agents.builders import MiddlewareDependencies
from src.agent_core.agents.factory import build_agent
from src.agent_core.agents.middlewares import prompt_caching
from src.agent_core.agents.middlewares.prompt_caching import (
    PromptCacheMiddleware,
    PromptCacheSettings,
    resolve_prompt_cache_family,
)
from src.agent_core.agents.settings import AgentCapabilities, AgentSpec
from tests.unit.agent_core._fakes import ToolSupportingFakeModel
from tests.unit.agent_core._harness_helpers import _reset_harness_profiles

if TYPE_CHECKING:
    from collections.abc import Callable

_ANTHROPIC_CACHE = {'type': 'ephemeral', 'ttl': '5m'}


def _model(provider: str, model_name: str) -> ToolSupportingFakeModel:
    """Создать fake-модель с заданными `ls_provider`/`ls_model_name`."""
    return ToolSupportingFakeModel(messages=iter(()), provider_label=provider, model_name=model_name)


@tool
def _lookup(query: str) -> str:
    """Найти факт по запросу."""
    return query


def _request(
    model: Any,
    *,
    system: SystemMessage | None = None,
    messages: list[Any] | None = None,
    tools: list[Any] | None = None,
    model_settings: dict[str, Any] | None = None,
) -> ModelRequest[Any]:
    return ModelRequest(
        model=model,
        system_message=system if system is not None else SystemMessage(content='Ты тестовый ассистент.'),
        messages=messages if messages is not None else [HumanMessage(content='Привет')],
        tools=tools,
        model_settings=model_settings,
    )


def _sync_handler(seen: list[ModelRequest[Any]]) -> Callable[[ModelRequest[Any]], ModelResponse[Any]]:
    def _handler(request: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(request)
        return ModelResponse(result=[AIMessage(content='ok')])

    return _handler


@pytest.mark.parametrize(
    ('provider', 'model_name', 'expected'),
    [
        ('anthropic', 'claude-sonnet-4', prompt_caching.PromptCacheFamily.ANTHROPIC),
        ('', 'claude-3-5-sonnet', prompt_caching.PromptCacheFamily.ANTHROPIC),
        ('openai', 'gpt-4o', prompt_caching.PromptCacheFamily.OPENAI),
        ('openai_compatible', 'claude-sonnet-4', prompt_caching.PromptCacheFamily.OPENAI),
        ('deepseek', 'deepseek-chat', prompt_caching.PromptCacheFamily.UNSUPPORTED),
        ('ollama', 'qwen3:8b', prompt_caching.PromptCacheFamily.UNSUPPORTED),
    ],
)
def test_model_family_detection_uses_provider_and_model_id(
    provider: str,
    model_name: str,
    expected: prompt_caching.PromptCacheFamily,
) -> None:
    """Семейство определяется по провайдеру/модели без сети; Claude за OpenAI — OpenAI."""
    assert resolve_prompt_cache_family(_model(provider, model_name)) is expected


def test_model_family_detection_uses_llm_type_and_class_name_without_provider() -> None:
    """Без `ls_provider` семейство подсказывают `_llm_type` и имя класса модели."""

    class _NoMetaFake(ToolSupportingFakeModel):
        def _get_ls_params(self, stop: list[str] | None = None, **kwargs: Any) -> Any:
            del stop, kwargs
            return {}

    class ChatAnthropic(_NoMetaFake):
        pass

    anon = _NoMetaFake(messages=iter(()), provider_label='', model_name='')
    anthropic_typed = ChatAnthropic(messages=iter(()), provider_label='', model_name='')

    assert resolve_prompt_cache_family(anon) is prompt_caching.PromptCacheFamily.UNSUPPORTED
    assert resolve_prompt_cache_family(anthropic_typed) is prompt_caching.PromptCacheFamily.ANTHROPIC


def test_anthropic_auto_tags_system_string_idempotently() -> None:
    """Auto для Anthropic превращает system-строку в блок с TTL и не дублирует разметку."""
    middleware = PromptCacheMiddleware(settings=PromptCacheSettings(min_tokens=1))
    original = SystemMessage(content='Стабильный системный промпт.')
    request = _request(_model('anthropic', 'claude-sonnet-4'), system=original)
    seen: list[ModelRequest[Any]] = []

    # Act
    middleware.wrap_model_call(request, _sync_handler(seen))
    first = seen[0]
    middleware.wrap_model_call(first, _sync_handler(seen))
    second = seen[1]

    # Assert
    assert original.content == 'Стабильный системный промпт.'
    assert first.system_message is not None
    assert first.system_message.content == [
        {'type': 'text', 'text': 'Стабильный системный промпт.', 'cache_control': _ANTHROPIC_CACHE},
    ]
    assert second.system_message is not None
    assert second.system_message.content == first.system_message.content


def test_anthropic_preserves_existing_system_blocks_and_trailing_cache_control() -> None:
    """Существующие блоки не теряются; уже помеченный system не перезаписывается."""
    middleware = PromptCacheMiddleware(settings=PromptCacheSettings(min_tokens=1))

    system = SystemMessage(
        content=[
            {'type': 'text', 'text': 'Первый блок'},
            {'type': 'text', 'text': 'Второй блок'},
        ]
    )
    seen: list[ModelRequest[Any]] = []
    middleware.wrap_model_call(_request(_model('anthropic', 'claude-sonnet-4'), system=system), _sync_handler(seen))

    assert seen[0].system_message is not None
    blocks = seen[0].system_message.content
    assert blocks[0] == {'type': 'text', 'text': 'Первый блок'}
    assert blocks[1] == {'type': 'text', 'text': 'Второй блок', 'cache_control': _ANTHROPIC_CACHE}

    marked = SystemMessage(content=[{'type': 'text', 'text': 'x', 'cache_control': {'type': 'ephemeral', 'ttl': '1h'}}])
    seen.clear()
    middleware.wrap_model_call(_request(_model('anthropic', 'claude-sonnet-4'), system=marked), _sync_handler(seen))
    assert seen[0].system_message is not None
    assert seen[0].system_message.content == marked.content


def test_anthropic_tags_last_tool_without_mutating_original_and_skips_foreign_dicts() -> None:
    """Последний `BaseTool` получает `cache_control` в extras; OpenAI-dict не меняется."""
    middleware = PromptCacheMiddleware(settings=PromptCacheSettings(min_tokens=1))
    first = _lookup
    second = _lookup
    tools: list[Any] = [first, second]
    seen: list[ModelRequest[Any]] = []

    middleware.wrap_model_call(
        _request(_model('anthropic', 'claude-sonnet-4'), tools=tools),
        _sync_handler(seen),
    )

    tagged = seen[0].tools
    assert tagged is not None
    assert len(tagged) == 2
    assert tagged[0] is first
    assert isinstance(tagged[1], BaseTool)
    assert tagged[1].extras == {'cache_control': _ANTHROPIC_CACHE}
    assert not getattr(first, 'extras', None)

    foreign = [{'type': 'function', 'function': {'name': 'f', 'parameters': {}}}]
    seen.clear()
    middleware.wrap_model_call(
        _request(_model('anthropic', 'claude-sonnet-4'), tools=foreign),
        _sync_handler(seen),
    )
    assert seen[0].tools == foreign


def test_min_tokens_disables_cache_fields_below_threshold() -> None:
    """Короткий стабильный префикс не получает cache-поля ни у Anthropic, ни у OpenAI."""
    settings = PromptCacheSettings(min_tokens=10_000)
    middleware = PromptCacheMiddleware(
        settings=settings,
        context_provider=lambda: {'user_id': 'u1', 'thread_id': 't1'},
    )
    anthropic_request = _request(_model('anthropic', 'claude-sonnet-4'))
    openai_request = _request(_model('openai', 'gpt-4o'))
    seen: list[ModelRequest[Any]] = []

    middleware.wrap_model_call(anthropic_request, _sync_handler(seen))
    middleware.wrap_model_call(openai_request, _sync_handler(seen))

    assert seen[0].system_message == anthropic_request.system_message
    assert seen[0] == anthropic_request
    assert seen[1] == openai_request


def test_mode_off_and_unsupported_provider_are_noop() -> None:
    """`off` и неподдерживаемые модели не добавляют cache-поля."""
    off = PromptCacheMiddleware(settings=PromptCacheSettings(mode='off', min_tokens=1))
    unsupported = PromptCacheMiddleware(settings=PromptCacheSettings(min_tokens=1))
    seen: list[ModelRequest[Any]] = []

    openai_request = _request(_model('openai', 'gpt-4o'))
    off.wrap_model_call(openai_request, _sync_handler(seen))
    ollama_request = _request(_model('ollama', 'qwen3:8b'))
    unsupported.wrap_model_call(ollama_request, _sync_handler(seen))

    assert seen == [openai_request, ollama_request]


def test_explicit_anthropic_mode_does_not_touch_openai_model() -> None:
    """Явный `anthropic_ephemeral` на OpenAI-семействе — no-op, а не чужие поля."""
    middleware = PromptCacheMiddleware(settings=PromptCacheSettings(mode='anthropic_ephemeral', min_tokens=1))
    request = _request(_model('openai', 'gpt-4o'))
    seen: list[ModelRequest[Any]] = []

    middleware.wrap_model_call(request, _sync_handler(seen))

    assert seen == [request]


def test_openai_prompt_cache_key_is_deterministic_by_user_thread_and_prefix() -> None:
    """Ключ детерминирован, различается между пользователями/тредами и не зависит от сообщений."""
    middleware = PromptCacheMiddleware(
        settings=PromptCacheSettings(min_tokens=1),
        context_provider=lambda: {'user_id': 'user-a', 'thread_id': 'thread-1'},
    )
    model = _model('openai', 'gpt-4o')
    request = _request(model, messages=[HumanMessage(content='первый вопрос')])
    seen: list[ModelRequest[Any]] = []

    middleware.wrap_model_call(request, _sync_handler(seen))
    middleware.wrap_model_call(request, _sync_handler(seen))
    first_key = seen[0].model_settings['prompt_cache_key']
    second_key = seen[1].model_settings['prompt_cache_key']

    assert first_key == second_key
    assert len(first_key) == 32

    same_context_other_message = PromptCacheMiddleware(
        settings=PromptCacheSettings(min_tokens=1),
        context_provider=lambda: {'user_id': 'user-a', 'thread_id': 'thread-1'},
    )
    changed_message_request = _request(model, messages=[HumanMessage(content='другой вопрос')])
    seen.clear()
    same_context_other_message.wrap_model_call(changed_message_request, _sync_handler(seen))
    assert seen[0].model_settings['prompt_cache_key'] == first_key

    other_user = PromptCacheMiddleware(
        settings=PromptCacheSettings(min_tokens=1),
        context_provider=lambda: {'user_id': 'user-b', 'thread_id': 'thread-1'},
    )
    other_thread = PromptCacheMiddleware(
        settings=PromptCacheSettings(min_tokens=1),
        context_provider=lambda: {'user_id': 'user-a', 'thread_id': 'thread-2'},
    )
    seen.clear()
    other_user.wrap_model_call(request, _sync_handler(seen))
    other_thread.wrap_model_call(request, _sync_handler(seen))
    assert seen[0].model_settings['prompt_cache_key'] != first_key
    assert seen[1].model_settings['prompt_cache_key'] != first_key


def test_openai_preserves_existing_key_and_requires_context() -> None:
    """Существующий ключ не перетирается; без `user_id`/`thread_id` ключ не добавляется."""
    explicit = _request(_model('openai', 'gpt-4o'), model_settings={'prompt_cache_key': 'explicit'})
    seen: list[ModelRequest[Any]] = []
    middleware = PromptCacheMiddleware(
        settings=PromptCacheSettings(min_tokens=1),
        context_provider=lambda: {'user_id': 'u1', 'thread_id': 't1'},
    )
    middleware.wrap_model_call(explicit, _sync_handler(seen))
    assert seen[0].model_settings == {'prompt_cache_key': 'explicit'}

    no_context = PromptCacheMiddleware(
        settings=PromptCacheSettings(min_tokens=1),
        context_provider=dict,
    )
    plain = _request(_model('openai', 'gpt-4o'))
    seen.clear()
    no_context.wrap_model_call(plain, _sync_handler(seen))
    assert seen[0] == plain


def test_anthropic_user_prefix_disabled_keeps_history_untouched() -> None:
    """При `user_prefix_enabled=False` история с памятью и вложениями не получает cache_control."""
    middleware = PromptCacheMiddleware(
        settings=PromptCacheSettings(min_tokens=1, user_prefix_enabled=False),
        context_provider=lambda: {'user_id': 'u1', 'thread_id': 't1'},
    )
    messages = [
        HumanMessage(content='<memory_context>user memory</memory_context>\nВопрос'),
        AIMessage(content='Ответ ассистента'),
    ]
    request = _request(_model('anthropic', 'claude-sonnet-4'), messages=messages)
    seen: list[ModelRequest[Any]] = []

    middleware.wrap_model_call(request, _sync_handler(seen))

    assert seen[0].messages == messages
    assert all(
        'cache_control' not in block
        for message in seen[0].messages
        for block in (message.content if isinstance(message.content, list) else [])
    )


def test_anthropic_user_prefix_opt_in_tags_ai_boundary_not_human_memory() -> None:
    """Opt-in помечает завершённый AI-блок и никогда не помечает HumanMessage с памятью."""
    middleware = PromptCacheMiddleware(
        settings=PromptCacheSettings(min_tokens=1, user_prefix_enabled=True),
        context_provider=lambda: {'user_id': 'u1', 'thread_id': 't1'},
    )
    memory_message = HumanMessage(content='<memory_context>user memory</memory_context>\nВопрос')
    messages = [memory_message, AIMessage(content='Ответ ассистента')]
    request = _request(_model('anthropic', 'claude-sonnet-4'), messages=messages)
    seen: list[ModelRequest[Any]] = []

    middleware.wrap_model_call(request, _sync_handler(seen))

    result_messages = seen[0].messages
    assert result_messages[0] == memory_message
    assert result_messages[1].content == [
        {'type': 'text', 'text': 'Ответ ассистента', 'cache_control': _ANTHROPIC_CACHE},
    ]


async def test_awrap_applies_caching_and_fail_open_keeps_request(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Async-путь применяет политику; ошибка подготовки не роняет вызов и логируется."""
    caplog.set_level(logging.WARNING)
    middleware = PromptCacheMiddleware(settings=PromptCacheSettings(min_tokens=1))
    model = _model('anthropic', 'claude-sonnet-4')
    request = _request(model)
    seen: list[ModelRequest[Any]] = []

    async def _handler(req: ModelRequest[Any]) -> ModelResponse[Any]:
        seen.append(req)
        return ModelResponse(result=[AIMessage(content='ok')])

    await middleware.awrap_model_call(request, _handler)
    assert seen[0].system_message is not None
    assert seen[0].system_message.content == [
        {'type': 'text', 'text': 'Ты тестовый ассистент.', 'cache_control': _ANTHROPIC_CACHE}
    ]

    seen.clear()

    def _boom(self: PromptCacheMiddleware, req: ModelRequest[Any]) -> ModelRequest[Any]:
        del self, req
        raise RuntimeError('boom')

    monkeypatch.setattr(PromptCacheMiddleware, '_apply', _boom)
    response = await middleware.awrap_model_call(request, _handler)

    assert response.result[0].content == 'ok'
    assert seen == [request]
    assert any('prompt caching не применён' in record.getMessage() for record in caplog.records)
    assert all('boom' not in record.getMessage() for record in caplog.records)


async def test_effective_stack_replaces_deepagents_anthropic_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    """Наш middleware занимает слот deepagents, а не добавляет второй cache-breakpoint истории."""
    _reset_harness_profiles()
    original = deepagents_graph.create_agent
    captured: list[list[Any]] = []

    def _recording_create(model: Any, **kwargs: Any) -> Any:
        captured.append(list(kwargs.get('middleware') or []))
        return original(model, **kwargs)

    monkeypatch.setattr(deepagents_graph, 'create_agent', _recording_create)
    model = _model('anthropic', 'claude-3-5-sonnet')
    spec = AgentSpec(
        name='prompt_cache_probe',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(
            todo_list=False,
            think=False,
            summarization=False,
            context_editing=False,
            filesystem_mode='none',
            model_retries=0,
            tool_retries=0,
            handle_tool_errors=True,
        ),
    )
    middleware = PromptCacheMiddleware(settings=PromptCacheSettings(min_tokens=1))
    try:
        await build_agent(
            spec,
            model=model,
            deps=MiddlewareDependencies(extra_middleware=(middleware,)),
            tracing=False,
        )
        slot = [item for item in captured[-1] if getattr(item, 'name', None) == 'AnthropicPromptCachingMiddleware']
        assert slot == [middleware]
    finally:
        _reset_harness_profiles()
