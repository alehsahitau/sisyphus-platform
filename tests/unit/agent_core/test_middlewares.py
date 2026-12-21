"""Тесты middleware/composition root (часть старого монолита)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, cast

import pytest
from deepagents.backends import StateBackend
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.errors import GraphBubbleUp

from src.agent_core.agents import (
    AgentCapabilities,
    FallbackPrivacyError,
    MiddlewareDependencies,
    SubAgentSpec,
    build_declarative_subagents,
    build_main_middlewares,
    build_middlewares_for_subagent_spec,
    build_reviewer_middlewares,
    build_subagent_middlewares,
    create_human_in_the_loop_middleware,
    create_model_call_limit_middleware,
    create_model_fallback_middleware,
    create_model_retry_middleware,
    create_subagent_middleware,
    create_summarization_middleware,
    create_todo_list_middleware,
    create_tool_call_limit_middleware,
    create_tool_error_middleware,
    create_tool_retry_middleware,
    middleware_names,
)
from src.agent_core.agents.middlewares import (
    ScreeningBinding,
    ToolScreeningOutcome,
    ToolScreeningRequest,
)
from tests.unit.agent_core._middleware_helpers import _FakeChatModel, _StubToolRequest


class _NeverCalledPort:
    """Порт screening для проверки сборки: оценка вызова не выполняется."""

    async def assess_tool(self, request: ToolScreeningRequest) -> ToolScreeningOutcome:
        raise AssertionError('порт не должен вызываться на этапе сборки middleware')


def test_all_ten_middleware_factories_create_fresh_instances() -> None:
    """Проверить, что все 10 фабрик создают новые экземпляры (без глобальных синглтонов)."""
    fake_m1 = _FakeChatModel(messages=iter([AIMessage(content='m1')]))
    fake_m2 = _FakeChatModel(messages=iter([AIMessage(content='m2')]))

    te1, te2 = create_tool_error_middleware(), create_tool_error_middleware()
    tr1, tr2 = create_tool_retry_middleware(), create_tool_retry_middleware()
    mr1, mr2 = create_model_retry_middleware(), create_model_retry_middleware()
    mf1, mf2 = (
        create_model_fallback_middleware((fake_m1,)),
        create_model_fallback_middleware((fake_m2,)),
    )
    sm1, sm2 = (
        create_summarization_middleware(
            fake_m1,
            backend=StateBackend(),
            trigger=('messages', 40),
            keep=('messages', 10),
        ),
        create_summarization_middleware(
            fake_m2,
            backend=StateBackend(),
            trigger=('messages', 40),
            keep=('messages', 10),
        ),
    )
    hitl1, hitl2 = (
        create_human_in_the_loop_middleware({'write_file': True}),
        create_human_in_the_loop_middleware({'write_file': True}),
    )
    mcl1, mcl2 = (
        create_model_call_limit_middleware(run_limit=10),
        create_model_call_limit_middleware(run_limit=10),
    )
    tcl1, tcl2 = (
        create_tool_call_limit_middleware(run_limit=5),
        create_tool_call_limit_middleware(run_limit=5),
    )
    todo1, todo2 = create_todo_list_middleware(), create_todo_list_middleware()
    sub1, sub2 = (
        create_subagent_middleware(
            backend=StateBackend(),
            subagents=[
                {
                    'name': 'worker',
                    'description': 'Тестовый воркер',
                    'system_prompt': 'Ты воркер.',
                    'model': fake_m1,
                    'tools': [],
                    'middleware': [],
                }
            ],
        ),
        create_subagent_middleware(
            backend=StateBackend(),
            subagents=[
                {
                    'name': 'worker',
                    'description': 'Тестовый воркер',
                    'system_prompt': 'Ты воркер.',
                    'model': fake_m2,
                    'tools': [],
                    'middleware': [],
                }
            ],
        ),
    )

    pairs = [
        (te1, te2, 'ToolErrorMiddleware'),
        (tr1, tr2, 'ToolRetryMiddleware'),
        (mr1, mr2, 'ModelRetryMiddleware'),
        (mf1, mf2, 'ModelFallbackMiddleware'),
        (sm1, sm2, 'SummarizationMiddleware'),
        (hitl1, hitl2, 'HumanInTheLoopMiddleware'),
        (mcl1, mcl2, 'ModelCallLimitMiddleware'),
        (tcl1, tcl2, 'ToolCallLimitMiddleware'),
        (todo1, todo2, 'TodoListMiddleware'),
        (sub1, sub2, 'SubAgentMiddleware'),
    ]
    for first, second, expected_name in pairs:
        assert first is not second
        assert first.name == expected_name


def test_tool_retry_allow_list_excludes_side_effects() -> None:
    """Ретраятся только идемпотентные инструменты из allow-list, side-effect — никогда."""
    retry_mw = create_tool_retry_middleware(
        max_retries=1,
        tools=['search_memory', 'search_public_web'],
    )

    assert retry_mw._should_retry_tool('search_memory')  # проверка контракта allow-list
    assert retry_mw._should_retry_tool('search_public_web')
    assert not retry_mw._should_retry_tool('propose_memory')
    assert not retry_mw._should_retry_tool('execute')

    with pytest.raises(ValueError, match='side-effect'):
        AgentCapabilities(retryable_tools=('propose_memory',), side_effect_tools=('propose_memory',))
    with pytest.raises(ValueError, match='side-effect'):
        AgentCapabilities(retryable_tools=('execute',), side_effect_tools=('execute',))


async def test_tool_error_and_tool_retry_onion_composition() -> None:
    """Проверить композицию `ToolErrorMiddleware` (внешний) + `ToolRetryMiddleware(on_failure='error')` (внутренний)."""
    error_mw = create_tool_error_middleware(mask_errors=True)
    retry_mw = create_tool_retry_middleware(
        max_retries=2,
        on_failure='error',
        initial_delay=0.0,
        backoff_factor=0.0,
        jitter=False,
    )

    attempts = 0
    req = _StubToolRequest(tool_call={'name': 'read_document', 'args': {'section': 'summary'}, 'id': 'call-sql-1'})

    async def _failing_tool(_r: Any) -> ToolMessage:
        nonlocal attempts
        attempts += 1
        raise RuntimeError('Ошибка подключения с ключом sk-1234567890abcdef1234567890abcdef')

    async def _inner_wrapped(r: Any) -> Any:
        return await retry_mw.awrap_tool_call(r, _failing_tool)

    result = await error_mw.awrap_tool_call(req, _inner_wrapped)  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest
    assert attempts == 3  # 1 основная попытка + 2 ретрая
    assert isinstance(result, ToolMessage)
    assert result.status == 'error'
    assert 'read_document' in str(result.content)
    assert 'RuntimeError' in str(result.content)
    assert 'sk-1234567890abcdef1234567890abcdef' not in str(result.content)
    assert '<API_KEY>' in str(result.content)

    # Проверяем, что служебное исключение LangGraph (GraphBubbleUp) пробрасывается без перехвата:
    async def _bubble_up_tool(_r: Any) -> ToolMessage:
        raise GraphBubbleUp

    with pytest.raises(GraphBubbleUp):
        await error_mw.awrap_tool_call(
            req,  # ty: ignore[invalid-argument-type]  # тестовый двойник ToolCallRequest
            lambda r: retry_mw.awrap_tool_call(r, _bubble_up_tool),
        )


async def test_model_fallback_and_model_retry_onion_and_privacy_guard() -> None:
    """Проверить `ModelFallbackMiddleware` + `ModelRetryMiddleware` и защиту приватности `Local -> Cloud`."""
    fallback_m = _FakeChatModel(
        messages=iter([AIMessage(content='ответ резервной модели')]),
        model_name='mistral-large-latest',
        provider_label='mistral',
    )

    # Блокировка неявного выхода из локального ollama во внешний mistral:
    with pytest.raises(FallbackPrivacyError, match='allow_external_fallback=False'):
        create_model_fallback_middleware(
            (fallback_m,),
            primary_provider='ollama',
            fallback_providers=('mistral',),
            allow_external_fallback=False,
        )

    # Разрешённый fallback при allow_external_fallback=True:
    fb_mw = create_model_fallback_middleware(
        (fallback_m,),
        primary_provider='ollama',
        fallback_providers=('mistral',),
        allow_external_fallback=True,
    )
    retry_mw = create_model_retry_middleware(
        max_retries=1,
        on_failure='error',
        initial_delay=0.0,
        backoff_factor=0.0,
        jitter=False,
    )

    primary_m = _FakeChatModel(messages=iter([AIMessage(content='primary')]))
    req = ModelRequest(model=primary_m, messages=[HumanMessage(content='тест')])
    primary_calls = 0

    async def _handler(r: ModelRequest[Any]) -> ModelResponse[Any]:
        nonlocal primary_calls
        if r.model is primary_m:
            primary_calls += 1
            raise TimeoutError('Primary Ollama timeout')
        return ModelResponse(result=[AIMessage(content='ответ резервной модели')])

    async def _retrying_handler(r: ModelRequest[Any]) -> ModelResponse[Any]:
        return cast('ModelResponse[Any]', await retry_mw.awrap_model_call(r, _handler))

    resp = await fb_mw.awrap_model_call(req, _retrying_handler)
    assert primary_calls == 2  # 1 основная + 1 ретрай перед переключением на fallback
    assert isinstance(resp, ModelResponse)
    assert resp.result[0].content == 'ответ резервной модели'


def test_middleware_ordering_and_specialized_subagent_builders() -> None:
    """Проверить порядок в `build_main_middlewares` и изоляцию специализированных билдеров субагентов."""
    sum_model = _FakeChatModel(messages=iter([AIMessage(content='summary')]))
    fb_model = _FakeChatModel(messages=iter([AIMessage(content='fb')]))

    caps = AgentCapabilities(
        todo_list=True,
        think=True,
        summarization=True,
        summarization_trigger=50,
        summarization_keep=15,
        model_call_limit=20,
        tool_call_limit=8,
        model_retries=2,
        tool_retries=2,
        handle_tool_errors=True,
        fallback_providers=('vllm',),
        filesystem_mode='read_only',
    )
    deps = MiddlewareDependencies(
        summarization_model=sum_model,
        fallback_models=(fb_model,),
        primary_provider='ollama',
        fallback_providers=('vllm',),
        allow_external_fallback=False,
    )
    main_stack = build_main_middlewares(caps, deps=deps, backend=StateBackend())
    names = middleware_names(main_stack)

    assert names == (
        'TodoListMiddleware',
        'SummarizationMiddleware',
        'ThinkMiddleware',
        'ModelCallLimitMiddleware',
        'BudgetFinalizeMiddleware',
        'ToolCallLimitMiddleware',
        'LoopGuardMiddleware',
        'ModelFallbackMiddleware',
        'ModelRetryMiddleware',
        'ToolErrorMiddleware',
        'ToolRetryMiddleware',
        'ToolAttemptMiddleware',
        'AgentToolPolicyMiddleware',
    )

    # Screening вставляется сразу после resilience-блока и до HITL; при
    # `screening=None` порядок не меняется.
    screening = ScreeningBinding(port=_NeverCalledPort(), monitored_tools=frozenset({'search_market'}))
    screened_names = middleware_names(
        build_main_middlewares(caps, deps=replace(deps, screening=screening), backend=StateBackend())
    )
    assert screened_names == (*names[:12], 'ToolScreeningMiddleware', *names[12:])

    # Проверяем, что специализированные субагенты получают свои билдеры, а не копию родителя:
    reviewer_stack = build_reviewer_middlewares(deps=replace(deps, screening=screening))
    reviewer_names = middleware_names(reviewer_stack)
    assert 'TodoListMiddleware' not in reviewer_names
    assert 'ThinkMiddleware' in reviewer_names
    assert 'ToolErrorMiddleware' in reviewer_names
    assert 'ToolRetryMiddleware' in reviewer_names
    assert 'ToolScreeningMiddleware' not in reviewer_names

    worker_stack = build_subagent_middlewares(think=False, deps=replace(deps, screening=screening))
    assert 'ToolScreeningMiddleware' not in middleware_names(worker_stack)
    worker_token = next(
        mw for mw in worker_stack if isinstance(mw, object) and getattr(mw, 'name', '') == 'ThinkMiddleware'
    )
    assert getattr(worker_token, 'enabled', True) is False

    # Проверяем декларативную сборку SubAgent для create_deep_agent(subagents=...):
    reviewer_spec = SubAgentSpec(
        name='reviewer',
        description='Проверяет корректность изменений.',
        system_prompt='Ты ревьюер документа.',
        middleware_profile='reviewer',
    )
    planner_spec = SubAgentSpec(
        name='market_planner',
        description='Считает зарплатные перцентили.',
        system_prompt='Ты аналитик рынка.',
        middleware_profile='subagent',
    )
    decl_subagents = build_declarative_subagents((reviewer_spec, planner_spec), default_model=sum_model)
    assert len(decl_subagents) == 2
    assert decl_subagents[0]['name'] == 'reviewer'
    assert 'TodoListMiddleware' not in middleware_names(decl_subagents[0]['middleware'])
    assert build_middlewares_for_subagent_spec(planner_spec)
