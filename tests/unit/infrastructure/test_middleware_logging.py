"""Тесты логирования/наблюдаемости (часть старого монолита)."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from src.agent_core.agents import (
    AgentRuntimeConfig,
    AgentSpec,
    FallbackPrivacyError,
    SubAgentSpec,
    build_agent,
    create_model_call_limit_middleware,
    create_model_fallback_middleware,
    create_model_retry_middleware,
    create_tool_call_limit_middleware,
    create_tool_error_middleware,
    create_tool_retry_middleware,
    validate_fallback_privacy,
)
from src.agent_core.agents.middlewares.tool_policy import AgentToolPolicyMiddleware
from src.agent_core.harness import (
    HarnessCompatibilityError,
    ThinkMiddleware,
    ToolSchemaSanitizerMiddleware,
)
from src.agent_core.registry import AgentAccessDeniedError, AgentRegistry, UnknownAgentError
from src.infrastructure.logging import (
    clear_log_context,
)
from tests.unit.infrastructure._observability_helpers import (
    _capture_json_logs,
    _FakeModel,
    _parse_json_lines,
)


async def test_log_levels_in_fallback_retry_and_limit_middlewares() -> None:
    """Проверить уровни логов (`WARNING`, `ERROR`, `FATAL`) в `ModelFallback`, `ModelRetry` и `*CallLimitMiddleware`."""
    clear_log_context()
    buf, _ = _capture_json_logs()

    with pytest.raises(FallbackPrivacyError):
        validate_fallback_privacy(
            primary_provider='ollama',
            fallback_providers=('mistral',),
            allow_external_fallback=False,
        )

    primary_m = _FakeModel(messages=iter([AIMessage(content='primary')]))
    fallback_m = _FakeModel(messages=iter([AIMessage(content='fallback ok')]), model_name='Qwen/Qwen3-8B')
    fb_mw = create_model_fallback_middleware(
        (fallback_m,),
        primary_provider='ollama',
        fallback_providers=('vllm',),
        allow_external_fallback=False,
    )
    retry_mw = create_model_retry_middleware(max_retries=1, on_failure='error', initial_delay=0.0, jitter=False)
    req = ModelRequest(model=primary_m, messages=[HumanMessage(content='привет')])

    async def _failing_primary(r: ModelRequest[Any]) -> ModelResponse[Any]:
        if r.model is primary_m:
            raise TimeoutError('ollama timeout')
        return ModelResponse(result=[AIMessage(content='fallback ok')])

    resp = await fb_mw.awrap_model_call(req, lambda r: retry_mw.awrap_model_call(r, _failing_primary))  # ty: ignore[invalid-argument-type]  # синхронный двойник callback в тесте
    assert isinstance(resp, ModelResponse)

    async def _always_failing(_r: ModelRequest[Any]) -> ModelResponse[Any]:
        raise RuntimeError('all models down')

    with pytest.raises(RuntimeError, match='all models down'):
        await fb_mw.awrap_model_call(req, _always_failing)

    m_limit_end = create_model_call_limit_middleware(run_limit=1, exit_behavior='end')
    end_res = m_limit_end.before_model({'run_model_call_count': 1, 'thread_model_call_count': 1}, None)  # ty: ignore[invalid-argument-type]  # middleware не использует runtime в этом тесте
    assert isinstance(end_res, dict)
    assert end_res.get('jump_to') == 'end'
    m_limit_err = create_model_call_limit_middleware(run_limit=1, exit_behavior='error')
    with pytest.raises(Exception, match='limit'):
        m_limit_err.before_model({'run_model_call_count': 1, 'thread_model_call_count': 1}, None)  # ty: ignore[invalid-argument-type]  # middleware не использует runtime в этом тесте

    t_limit_cont = create_tool_call_limit_middleware(run_limit=1, exit_behavior='continue')
    ai_with_two_calls = AIMessage(
        content='',
        tool_calls=[
            {'name': 'search', 'args': {}, 'id': 'tc1'},
            {'name': 'search', 'args': {}, 'id': 'tc2'},
        ],
    )
    t_res = t_limit_cont.after_model(
        {'messages': [ai_with_two_calls], 'run_tool_call_count': {}, 'thread_tool_call_count': {}},
        None,  # ty: ignore[invalid-argument-type]  # middleware не использует runtime в этом тесте
    )
    assert isinstance(t_res, dict)

    records = _parse_json_lines(buf)
    by_level: dict[str, list[str]] = {'DEBUG': [], 'INFO': [], 'WARNING': [], 'ERROR': [], 'FATAL': []}
    for r in records:
        by_level.setdefault(r['level'], []).append(r['message'])

    assert any('нарушение границы приватности' in m for m in by_level['FATAL'])
    assert any('повтор вызова модели' in m for m in by_level['WARNING'])
    assert any('переключение на резервную модель' in m for m in by_level['WARNING'])
    assert any('достигнут лимит вызовов модели' in m for m in by_level['WARNING'])
    assert any('достигнут лимит вызовов инструмента' in m for m in by_level['WARNING'])
    assert any('все резервные модели исчерпаны без успеха' in m for m in by_level['ERROR'])
    assert any('превышен лимит вызовов модели' in m for m in by_level['ERROR'])


async def test_log_levels_in_harness_policy_registry_and_subagents() -> None:
    """Проверить уровни логов (`DEBUG`, `INFO`, `WARNING`, `ERROR`) в `Harness`, `Think`, `Registry` и `SubAgents`."""
    from langchain_core.tools import StructuredTool  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    clear_log_context()
    buf, _ = _capture_json_logs()
    primary_m = _FakeModel(messages=iter([AIMessage(content='ok')]))

    user_tool = StructuredTool.from_function(func=lambda x: x, name='custom_tool', description='Тест')
    req_tools = ModelRequest(model=primary_m, messages=[HumanMessage(content='hi')], tools=[user_tool])
    codestral_soft = ToolSchemaSanitizerMiddleware(supports_tool_calling=False, strict_rejection=False)
    codestral_soft.wrap_model_call(req_tools, lambda _: ModelResponse(result=[AIMessage(content='ok')]))

    codestral_strict = ToolSchemaSanitizerMiddleware(supports_tool_calling=False, strict_rejection=True)
    with pytest.raises(HarnessCompatibilityError):
        codestral_strict.wrap_model_call(req_tools, lambda _: ModelResponse(result=[AIMessage(content='ok')]))

    think_mw = ThinkMiddleware(enabled=True, max_calls_per_turn=1)
    exhausted_msgs: list[Any] = [
        HumanMessage(content='q'),
        AIMessage(content='', tool_calls=[{'name': 'think', 'args': {'thought': '1'}, 'id': 'th1'}]),
        ToolMessage(content='ack', tool_call_id='th1', name='think'),
    ]
    req_think = ModelRequest(
        model=primary_m,
        messages=exhausted_msgs,
        tools=list(think_mw.tools),
        state={'messages': exhausted_msgs},
    )
    think_mw.wrap_model_call(req_think, lambda _: ModelResponse(result=[AIMessage(content='ok')]))

    policy_mw = AgentToolPolicyMiddleware(excluded_tools=frozenset({'execute'}))
    policy_mw.wrap_tool_call(
        type('Req', (), {'tool_call': {'name': 'execute', 'id': 'ex1'}})(),  # ty: ignore[invalid-argument-type]  # динамический двойник ToolCallRequest
        lambda _: ToolMessage(content='ok', tool_call_id='ex1'),
    )

    spec = AgentSpec(name='admin_only', system_prompt='Ты админ.', allowed_roles=('admin',))
    reg = AgentRegistry([spec])
    with pytest.raises(UnknownAgentError):
        reg.get_spec('missing')
    with pytest.raises(AgentAccessDeniedError):
        reg.check_access('admin_only', user_role='guest')

    sub_spec = SubAgentSpec(name='sub_empty', description='Пустой саб', system_prompt='Ты саб.')
    sub_handle = await build_agent(
        sub_spec,
        model=_FakeModel(messages=iter([AIMessage(content='')])),
        tracing=False,
    )
    from src.agent_core.agents import subagents as sub_mod  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    sub_out = await sub_mod._run_subagent(
        sub_handle,
        spec=sub_spec,
        config=AgentRuntimeConfig.load(),
        task='проверка пустого ответа',
        depth=0,
    )
    assert sub_out == AgentRuntimeConfig.load().delegation.empty_result_message

    records = _parse_json_lines(buf)
    by_level: dict[str, list[str]] = {'DEBUG': [], 'INFO': [], 'WARNING': [], 'ERROR': [], 'FATAL': []}
    for r in records:
        by_level.setdefault(r['level'], []).append(r['message'])

    assert any('deep-агент собран' in m for m in by_level['DEBUG'])
    assert any('делегирование задачи саб-агенту' in m for m in by_level['INFO'])
    assert any('инструменты исключены из запроса' in m for m in by_level['WARNING'])
    assert any('бюджет инструмента think на текущий ход исчерпан' in m for m in by_level['WARNING'])
    assert any('попытка вызова инструмента, отключённого политикой' in m for m in by_level['WARNING'])
    assert any('отказ в доступе к агенту по роли пользователя' in m for m in by_level['WARNING'])
    assert any('саб-агент не вернул текстового результата' in m for m in by_level['WARNING'])
    assert any('модель не поддерживает вызов инструментов, но переданы прикладные' in m for m in by_level['ERROR'])


def test_tool_error_and_tool_retry_continue_mode_logs_warning() -> None:
    """Проверить, что `ToolRetryMiddleware(on_failure='continue')` и `ToolErrorMiddleware` пишут `WARNING` с маскированием."""
    buf, _ = _capture_json_logs()
    retry_mw = create_tool_retry_middleware(max_retries=1, on_failure='continue', initial_delay=0.0, jitter=False)
    err_mw = create_tool_error_middleware(include_detail=False)

    req = type('Req', (), {'tool': None, 'tool_call': {'name': 'fetch_document', 'id': 'tc-1'}})()
    msg = retry_mw._handle_failure(
        'fetch_document',
        'tc-1',
        RuntimeError('secret sk-1234567890abcdef1234567890abcdef'),
        attempts_made=2,
    )
    assert isinstance(msg, ToolMessage)
    assert '<API_KEY>' in str(msg.content)

    res = err_mw.wrap_tool_call(
        req,  # ty: ignore[invalid-argument-type]  # динамический двойник ToolCallRequest
        lambda _: (_ for _ in ()).throw(ValueError('bad input')),
    )
    assert isinstance(res, ToolMessage)

    records = _parse_json_lines(buf)
    assert all(r['level'] == 'WARNING' for r in records)
    assert len(records) >= 2
    logging.getLogger('sisyphus').setLevel(logging.INFO)
