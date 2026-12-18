"""Критическая рубрика: триггеры, фиксированная политика, ревизия и деградация."""

from __future__ import annotations

import json
import logging
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from deepagents.middleware.rubric import RUBRIC_GRADER_MESSAGE_SOURCE, GraderResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage, add_notification_metadata
from langchain_core.tools import tool
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from pydantic import ValidationError

from src.agent_core import AgentCapabilities, AgentRuntimeConfig, AgentSpec, build_agent
from src.agent_core.agents import CapabilityDefaults
from src.agent_core.agents.middlewares.critical_rubric import (
    CriticalRubricMiddleware,
    _is_applied_success,
)
from src.agent_core.agents.middlewares.degraded import consume_degraded_reason, reset_degraded
from src.agent_core.agents.settings import CriticalRubricPolicy, step_budget
from src.agent_core.registry.specs import DEFAULT_PRODUCT_SPECS
from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from tests.unit.agent_core._fakes import ToolSupportingFakeModel
from tests.unit.agent_core._harness_helpers import _reset_harness_profiles

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig

_POLICY = CriticalRubricPolicy(
    rubric='FIXED RUBRIC: проверь применённый результат изменения.',
    trigger_tools=('apply_change',),
    max_iterations=2,
)


@pytest.fixture(autouse=True)
def _clean_degraded() -> Any:
    """Изолировать причину деградации между тестами."""
    reset_degraded()
    yield
    reset_degraded()


@tool
async def apply_change(section: str = 'summary') -> dict[str, Any]:
    """Вернуть строго успешный результат применённой мутации."""
    return {'status': 'ok', 'error_code': None, 'data': {'section': section, 'version': 3}}


def _fake_model() -> ToolSupportingFakeModel:
    return ToolSupportingFakeModel(messages=iter([AIMessage(content='unused')]))


def _runtime_stub(stream_writer: Any = None) -> Any:
    return SimpleNamespace(stream_writer=stream_writer, context=None)


def _graded(
    result: str,
    *,
    explanation: str = 'ok',
    criterion_name: str = 'criterion',
) -> GraderResponse:
    if result == 'failed':
        criteria: list[Any] = []
    elif result == 'needs_revision':
        criteria = [{'name': criterion_name, 'passed': False, 'gap': 'нужно исправить'}]
    else:
        criteria = [{'name': criterion_name, 'passed': True}]
    return GraderResponse(result=cast('Any', result), explanation=explanation, criteria=criteria)


def _critical_ai(call_id: str = 'call-1', name: str = 'apply_change') -> AIMessage:
    return AIMessage(content='', tool_calls=[{'name': name, 'args': {}, 'id': call_id}])


def _tool_message(
    envelope: dict[str, Any] | None = None,
    *,
    call_id: str = 'call-1',
    name: str = 'apply_change',
    status: str = 'success',
    content: Any = None,
    content_override: str | None = None,
) -> ToolMessage:
    body = content
    if body is None:
        body = content_override if content_override is not None else json.dumps(envelope or {}, ensure_ascii=False)
    return ToolMessage(content=body, tool_call_id=call_id, name=name, status=cast('Any', status))


def _qualifying_messages() -> list[Any]:
    return [
        HumanMessage(content='сделай'),
        _critical_ai(),
        _tool_message({'status': 'ok', 'error_code': None, 'data': {'version': 3}}),
        AIMessage(content='готово'),
    ]


def _patch_async_grader(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[GraderResponse | BaseException],
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def _fake(
        self: CriticalRubricMiddleware,
        state: Any,
        iteration: int,
        correction: str | None = None,
        *,
        context: object | None = None,
    ) -> GraderResponse:
        del self, correction, context
        calls.append({'rubric': state.get('rubric'), 'iteration': iteration, 'state': dict(state)})
        item = responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(CriticalRubricMiddleware, '_ainvoke_grader', _fake)
    return calls


def _patch_sync_grader(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[GraderResponse | BaseException],
) -> list[GraderResponse]:
    calls: list[GraderResponse] = []

    def _fake(
        self: CriticalRubricMiddleware,
        state: Any,
        iteration: int,
        correction: str | None = None,
        *,
        context: object | None = None,
    ) -> GraderResponse:
        del self, state, iteration, correction, context
        item = responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        calls.append(item)
        return item

    monkeypatch.setattr(CriticalRubricMiddleware, '_invoke_grader', _fake)
    return calls


def _apply_update(
    state: dict[str, Any], update: dict[str, Any] | None, extra: list[Any] | None = None
) -> dict[str, Any]:
    merged = dict(state)
    messages = list(state.get('messages', []))
    if update:
        merged.update({key: value for key, value in update.items() if key != 'messages'})
        messages.extend(update.get('messages', []))
    if extra:
        messages.extend(extra)
    merged['messages'] = messages
    return merged


def _capabilities(**overrides: Any) -> AgentCapabilities:
    values: dict[str, Any] = {
        'todo_list': False,
        'think': False,
        'summarization': False,
        'context_editing': False,
        'filesystem_mode': 'none',
        'model_call_limit': 3,
        'tool_call_limit': 5,
        'budget_finalize': False,
        'loop_guard': False,
        'model_retries': 0,
        'tool_retries': 0,
        'handle_tool_errors': False,
        'critical_rubric': _POLICY,
    }
    values.update(overrides)
    return AgentCapabilities(**values)


def _runtime(*, enabled: bool = True, model_call_limit: int = 3) -> AgentRuntimeConfig:
    return AgentRuntimeConfig(
        critical_rubric_enabled=enabled,
        capabilities=CapabilityDefaults(
            todo_list=False,
            summarization=False,
            context_editing=False,
            model_call_limit=model_call_limit,
            tool_call_limit=5,
            budget_finalize=False,
            loop_guard=False,
            model_retries=0,
            tool_retries=0,
            handle_tool_errors=False,
            filesystem_mode='none',
            allow_shell_execute=False,
            general_purpose_subagent=False,
        ),
    )


@pytest.mark.parametrize(
    ('case', 'messages'),
    [
        (
            'applied_version',
            [
                HumanMessage(content='сделай'),
                _critical_ai(),
                _tool_message({'status': 'ok', 'error_code': None, 'data': {'version': 3}}),
                AIMessage(content='готово'),
            ],
        ),
        (
            'applied_explicit_true',
            [
                HumanMessage(content='сделай'),
                _critical_ai(),
                _tool_message({'status': 'ok', 'error_code': None, 'data': {'applied': True, 'version': 2}}),
                AIMessage(content='готово'),
            ],
        ),
        (
            'synthetic_grader_does_not_reset_turn',
            [
                HumanMessage(content='сделай'),
                _critical_ai(),
                _tool_message({'status': 'ok', 'error_code': None, 'data': {'version': 3}}),
                add_notification_metadata(HumanMessage(content='ревизия'), source=RUBRIC_GRADER_MESSAGE_SOURCE),
                AIMessage(content='исправлено'),
            ],
        ),
        (
            'rejected_applied_false',
            [
                HumanMessage(content='сделай'),
                _critical_ai(),
                _tool_message({'status': 'ok', 'error_code': None, 'data': {'applied': False}}),
                AIMessage(content='готово'),
            ],
        ),
        (
            'pending',
            [
                HumanMessage(content='сделай'),
                _critical_ai(),
                _tool_message({'status': 'error', 'error_code': 'approval_pending', 'data': None}),
                AIMessage(content='готово'),
            ],
        ),
        (
            'no_change_status',
            [
                HumanMessage(content='сделай'),
                _critical_ai(),
                _tool_message({'status': 'ok', 'error_code': None, 'data': {'applied': True, 'status': 'no_change'}}),
                AIMessage(content='готово'),
            ],
        ),
        (
            'data_status_error',
            [
                HumanMessage(content='сделай'),
                _critical_ai(),
                _tool_message({'status': 'ok', 'error_code': None, 'data': {'applied': True, 'status': 'error'}}),
                AIMessage(content='готово'),
            ],
        ),
        (
            'error_envelope',
            [
                HumanMessage(content='сделай'),
                _critical_ai(),
                _tool_message({'status': 'error', 'error_code': 'internal', 'data': None}),
                AIMessage(content='готово'),
            ],
        ),
        (
            'error_code_with_ok_status',
            [
                HumanMessage(content='сделай'),
                _critical_ai(),
                _tool_message({'status': 'ok', 'error_code': 'internal', 'data': {'applied': True}}),
                AIMessage(content='готово'),
            ],
        ),
        (
            'read_only_tool',
            [
                HumanMessage(content='сделай'),
                _critical_ai(name='read_document'),
                _tool_message(
                    {'status': 'ok', 'error_code': None, 'data': {'applied': True}},
                    name='read_document',
                ),
                AIMessage(content='готово'),
            ],
        ),
        (
            'previous_turn',
            [
                HumanMessage(content='сделай'),
                _critical_ai(),
                _tool_message({'status': 'ok', 'error_code': None, 'data': {'version': 3}}),
                HumanMessage(content='другой вопрос'),
                AIMessage(content='ответ'),
            ],
        ),
        (
            'qa_without_mutation',
            [HumanMessage(content='вопрос'), AIMessage(content='ответ')],
        ),
        (
            'no_human',
            [
                _critical_ai(),
                _tool_message({'status': 'ok', 'error_code': None, 'data': {'version': 3}}),
            ],
        ),
        (
            'wrong_call_id',
            [
                HumanMessage(content='сделай'),
                _critical_ai(),
                _tool_message(
                    {'status': 'ok', 'error_code': None, 'data': {'version': 3}},
                    call_id='call-other',
                ),
            ],
        ),
        (
            'malformed_content',
            [
                HumanMessage(content='сделай'),
                _critical_ai(),
                _tool_message(content_override='not a json envelope'),
            ],
        ),
        (
            'tool_message_error_status',
            [
                HumanMessage(content='сделай'),
                _critical_ai(),
                _tool_message(
                    {'status': 'ok', 'error_code': None, 'data': {'version': 3}},
                    status='error',
                ),
            ],
        ),
    ],
)
async def test_trigger_matrix(
    case: str,
    messages: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Грейдер запускается только на строго успешной критической мутации текущего хода."""
    expected = case in {'applied_version', 'applied_explicit_true', 'synthetic_grader_does_not_reset_turn'}
    calls = _patch_async_grader(monkeypatch, [_graded('satisfied')])
    middleware = CriticalRubricMiddleware(policy=_POLICY, model=_fake_model())

    update = await middleware.aafter_agent({'messages': messages}, _runtime_stub())

    assert (update is not None) is expected, case
    assert len(calls) == int(expected), case
    if expected:
        assert calls[0]['rubric'] == _POLICY.rubric
    else:
        assert consume_degraded_reason() is None


def test_envelope_parser_accepts_dict_and_python_repr() -> None:
    """Envelope разбирается из mapping, JSON и строкового repr без ложного успеха."""
    applied = {'status': 'ok', 'error_code': None, 'data': {'applied': True}}
    assert _is_applied_success(applied)
    assert _is_applied_success(str(applied))
    assert not _is_applied_success('')
    assert not _is_applied_success({'status': 'ok', 'error_code': None, 'data': None})
    assert not _is_applied_success({'status': 'ok', 'error_code': None, 'data': {'applied': False}})


async def test_fixed_rubric_is_not_client_controlled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Клиентский rubric в состоянии не меняет политику и не мешает reset нового прохода."""
    calls = _patch_async_grader(monkeypatch, [_graded('satisfied')])
    middleware = CriticalRubricMiddleware(policy=_POLICY, model=_fake_model())
    state = {
        'messages': _qualifying_messages(),
        'rubric': 'CLIENT RUBRIC',
        '_active_rubric': 'CLIENT RUBRIC',
        '_rubric_status': 'satisfied',
        '_rubric_iterations': 2,
    }

    assert middleware.before_agent({'rubric': 'CLIENT RUBRIC'}, _runtime_stub()) is None
    update = await middleware.aafter_agent(state, _runtime_stub())

    assert update is not None
    assert calls[0]['rubric'] == _POLICY.rubric
    assert update['_active_rubric'] == _POLICY.rubric
    assert update['_rubric_iterations'] == 1
    assert state['rubric'] == 'CLIENT RUBRIC'


async def test_max_iterations_two_gives_revision_then_final_satisfied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Первый needs_revision даёт одну ревизию, второй проход завершает ход."""
    calls = _patch_async_grader(monkeypatch, [_graded('needs_revision'), _graded('satisfied')])
    middleware = CriticalRubricMiddleware(policy=_POLICY, model=_fake_model())
    state = {'messages': _qualifying_messages()}

    first = await middleware.aafter_agent(state, _runtime_stub())

    assert first is not None
    assert first['jump_to'] == 'model'
    assert first['_rubric_status'] == 'needs_revision'
    revision = first['messages'][0]
    assert revision.additional_kwargs.get('lc_source') == RUBRIC_GRADER_MESSAGE_SOURCE

    second_state = _apply_update(state, first, [AIMessage(content='исправлено')])
    second = await middleware.aafter_agent(second_state, _runtime_stub())

    assert second is not None
    assert 'jump_to' not in second
    assert second['_rubric_status'] == 'satisfied'
    assert second['_rubric_iterations'] == 2
    assert [call['iteration'] for call in calls] == [0, 1]
    assert consume_degraded_reason() is None


async def test_max_iterations_reached_marks_degraded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Два needs_revision исчерпывают лимит и дают degraded(rubric_max_iterations)."""
    calls = _patch_async_grader(monkeypatch, [_graded('needs_revision'), _graded('needs_revision')])
    middleware = CriticalRubricMiddleware(policy=_POLICY, model=_fake_model())
    state = {'messages': _qualifying_messages()}

    first = await middleware.aafter_agent(state, _runtime_stub())
    assert first is not None
    second_state = _apply_update(state, first, [AIMessage(content='исправлено')])
    second = await middleware.aafter_agent(second_state, _runtime_stub())

    assert second is not None
    assert 'jump_to' not in second
    assert second['_rubric_status'] == 'max_iterations_reached'
    assert len(calls) == 2
    assert consume_degraded_reason() == 'rubric_max_iterations'


async def test_new_grading_run_after_terminal_resets_bookkeeping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """После терминального статуса новый ход начинает свежий проход грейдера."""
    calls = _patch_async_grader(monkeypatch, [_graded('satisfied')])
    middleware = CriticalRubricMiddleware(policy=_POLICY, model=_fake_model())
    state = {
        'messages': _qualifying_messages(),
        '_active_rubric': _POLICY.rubric,
        '_rubric_status': 'max_iterations_reached',
        '_rubric_iterations': 2,
        '_current_grading_run_id': 'old-run',
        '_rubric_criteria': ['old'],
    }

    update = await middleware.aafter_agent(state, _runtime_stub())

    assert update is not None
    assert update['_current_grading_run_id'] != 'old-run'
    assert update['_rubric_iterations'] == 1
    assert update['_rubric_status'] == 'satisfied'
    assert calls[0]['state']['_current_grading_run_id'] != 'old-run'


@pytest.mark.parametrize(
    'exc',
    [RuntimeError('SECRET_PII_TOKEN'), NotImplementedError('structured output unsupported')],
    ids=['grader_exception', 'unsupported_structured_output'],
)
async def test_grader_exception_preserves_answer_and_marks_degraded(
    exc: Exception,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка грейдера не роняет ход, сохраняет ответ и не пишет текст исключения в лог."""
    calls = _patch_async_grader(monkeypatch, [exc])
    middleware = CriticalRubricMiddleware(policy=_POLICY, model=_fake_model())
    state = {'messages': [*_qualifying_messages(), AIMessage(content='ФИНАЛЬНЫЙ ОТВЕТ')]}

    with caplog.at_level(logging.DEBUG):
        update = await middleware.aafter_agent(state, _runtime_stub())

    assert update is not None
    assert 'messages' not in update
    assert 'jump_to' not in update
    assert update['_rubric_status'] == 'grader_error'
    assert calls
    assert consume_degraded_reason() == 'rubric_grader_error'
    assert 'SECRET_PII_TOKEN' not in caplog.text


async def test_failed_verdict_marks_grader_error_without_details(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`failed` от грейдера фиксированной рубрики — деградация без текста объяснения."""
    _patch_async_grader(monkeypatch, [_graded('failed', explanation='SECRET_EXPLANATION')])
    middleware = CriticalRubricMiddleware(policy=_POLICY, model=_fake_model())

    with caplog.at_level(logging.DEBUG):
        update = await middleware.aafter_agent({'messages': _qualifying_messages()}, _runtime_stub())

    assert update is not None
    assert 'messages' not in update
    assert update['_rubric_status'] == 'failed'
    assert consume_degraded_reason() == 'rubric_grader_error'
    assert 'SECRET_EXPLANATION' not in caplog.text


async def test_successful_evaluation_does_not_log_or_emit_criteria(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Критерии, объяснение и транскрипт не попадают в логи и stream-события."""
    _patch_async_grader(
        monkeypatch,
        [_graded('satisfied', explanation='SECRET_EXPLANATION', criterion_name='SECRET_CRITERION')],
    )
    events: list[dict[str, Any]] = []
    middleware = CriticalRubricMiddleware(policy=_POLICY, model=_fake_model())
    messages = [
        HumanMessage(content='SECRET_INPUT_TEXT'),
        _critical_ai(),
        _tool_message({'status': 'ok', 'error_code': None, 'data': {'version': 3, 'note': 'SECRET_TOOL'}}),
        AIMessage(content='SECRET_ANSWER'),
    ]

    with caplog.at_level(logging.DEBUG):
        update = await middleware.aafter_agent({'messages': messages}, _runtime_stub(events.append))

    assert update is not None
    for sentinel in ('SECRET_INPUT_TEXT', 'SECRET_TOOL', 'SECRET_ANSWER', 'SECRET_EXPLANATION', 'SECRET_CRITERION'):
        assert sentinel not in caplog.text
    assert events
    assert all('explanation' not in event and 'criteria' not in event for event in events)
    assert 'SECRET' not in repr(events)


def test_sync_after_agent_uses_same_trigger(monkeypatch: pytest.MonkeyPatch) -> None:
    """Синхронный `after_agent` оценивает квалифицирующий ход так же, как async."""
    calls = _patch_sync_grader(monkeypatch, [_graded('satisfied')])
    middleware = CriticalRubricMiddleware(policy=_POLICY, model=_fake_model())

    update = middleware.after_agent({'messages': _qualifying_messages()}, _runtime_stub())

    assert update is not None
    assert update['_rubric_status'] == 'satisfied'
    assert calls


def test_product_specs_have_no_critical_policy() -> None:
    """Продуктовые спеки платформы не прикрепляют критическую рубрику по умолчанию."""
    for spec in DEFAULT_PRODUCT_SPECS:
        assert spec.capabilities.critical_rubric is None
        for subagent in spec.capabilities.subagents:
            assert subagent.capabilities.critical_rubric is None


def test_policy_validation_and_no_default_in_config() -> None:
    """Политика отвергает пустые/дублирующиеся триггеры и лимит ниже 2."""
    with pytest.raises(ValidationError):
        CriticalRubricPolicy(rubric='x', trigger_tools=())
    with pytest.raises(ValidationError):
        CriticalRubricPolicy(rubric='x', trigger_tools=('a', 'a'))
    with pytest.raises(ValidationError):
        CriticalRubricPolicy(rubric='x', trigger_tools=('a',), max_iterations=1)
    config = Path(__file__).resolve().parents[3] / 'config' / 'agents.toml'
    data = tomllib.loads(config.read_text(encoding='utf-8'))
    assert 'critical_rubric_enabled' not in data


def test_runtime_flag_defaults_off_and_env_enables(monkeypatch: pytest.MonkeyPatch) -> None:
    """Флаг включается только opt-in через `AGENT_CRITICAL_RUBRIC_ENABLED`."""
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    monkeypatch.delenv('AGENT_CRITICAL_RUBRIC_ENABLED', raising=False)
    clear_config_cache()
    assert AgentRuntimeConfig.load().critical_rubric_enabled is False

    monkeypatch.setenv('AGENT_CRITICAL_RUBRIC_ENABLED', 'true')
    clear_config_cache()
    assert AgentRuntimeConfig.load().critical_rubric_enabled is True
    clear_config_cache()


async def test_factory_wires_middleware_only_with_policy_and_flag() -> None:
    """Флаг и политика вместе добавляют middleware; копия спеки сохраняет его."""
    _reset_harness_profiles()
    spec = AgentSpec(name='critical_probe', system_prompt='Ты тестовый агент.', capabilities=_capabilities())

    handle_off = await build_agent(spec, model=_fake_model(), config=_runtime(enabled=False), tracing=False)
    handle_on = await build_agent(spec, model=_fake_model(), config=_runtime(enabled=True), tracing=False)
    copied = spec.model_copy(
        update={'capabilities': spec.capabilities.model_copy(update={'interrupt_on': {'apply_change': True}})}
    )
    handle_copied = await build_agent(copied, model=_fake_model(), config=_runtime(enabled=True), tracing=False)
    plain = AgentSpec(
        name='plain_probe',
        system_prompt='Ты тестовый агент.',
        capabilities=_capabilities(critical_rubric=None),
    )
    handle_plain = await build_agent(plain, model=_fake_model(), config=_runtime(enabled=True), tracing=False)

    assert 'CriticalRubricMiddleware' not in handle_off.middleware
    assert handle_on.middleware.count('CriticalRubricMiddleware') == 1
    assert handle_copied.middleware.count('CriticalRubricMiddleware') == 1
    assert 'CriticalRubricMiddleware' not in handle_plain.middleware


async def test_step_budget_extends_by_revision_allowance() -> None:
    """Бюджет шагов растёт на ходы рубрики, не меняя `model_call_limit`."""
    _reset_harness_profiles()
    spec = AgentSpec(
        name='rubric_budget_probe',
        system_prompt='Ты тестовый агент.',
        tools=(apply_change,),
        capabilities=_capabilities(),
    )
    handle = await build_agent(
        spec, model=_fake_model(), config=_runtime(enabled=True, model_call_limit=3), tracing=False
    )
    nodes = handle.graph.get_graph().nodes
    base = step_budget(nodes, model_call_limit=3, tool_call_limit=5)
    extended = step_budget(nodes, model_call_limit=3, tool_call_limit=5, critical_rubric_turns=2)

    assert extended.required == base.required + extended.steps_per_turn * 2
    assert extended.model_call_limit == base.model_call_limit == 3
    assert handle.recursion_limit >= extended.required


async def test_graph_revision_loop_runs_at_computed_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Цикл критической ревизии доходит до финала на вычисленном бюджете шагов."""
    _reset_harness_profiles()
    model = ToolSupportingFakeModel(
        messages=iter(
            [
                _critical_ai(),
                AIMessage(content='первый ответ'),
                AIMessage(content='исправленный ответ'),
            ]
        )
    )
    spec = AgentSpec(
        name='critical_graph_probe',
        system_prompt='Ты тестовый агент.',
        tools=(apply_change,),
        capabilities=_capabilities(),
    )
    handle = await build_agent(spec, model=model, config=_runtime(enabled=True, model_call_limit=3), tracing=False)
    calls = _patch_async_grader(monkeypatch, [_graded('needs_revision'), _graded('satisfied')])

    answer = await handle.atext('улучши результат', session_id='crit-1', user_id='usr_1', run_id='run-1')

    assert answer == 'исправленный ответ'
    assert len(calls) == 2
    nodes = handle.graph.get_graph().nodes
    required = step_budget(nodes, model_call_limit=3, tool_call_limit=5, critical_rubric_turns=2).required
    assert handle.recursion_limit == required
    assert consume_degraded_reason() is None


async def test_hitl_interrupt_not_graded_and_resume_is_graded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Прерванный HITL-ход не оценивается; после approve грейдер запускается на итоге."""
    _reset_harness_profiles()
    calls = _patch_async_grader(monkeypatch, [_graded('satisfied')])
    model = ToolSupportingFakeModel(
        messages=iter(
            [
                _critical_ai(),
                AIMessage(content='после подтверждения'),
            ]
        )
    )
    spec = AgentSpec(
        name='critical_hitl_probe',
        system_prompt='Ты тестовый агент.',
        tools=(apply_change,),
        capabilities=_capabilities(interrupt_on={'apply_change': True}),
    )
    handle = await build_agent(
        spec,
        model=model,
        config=_runtime(enabled=True, model_call_limit=3),
        checkpointer=MemorySaver(),
        tracing=False,
    )
    config: RunnableConfig = {'configurable': {'thread_id': 'crit-hitl'}}

    paused = await handle.graph.ainvoke({'messages': [HumanMessage(content='сделай')]}, config=config)

    assert '__interrupt__' in paused
    assert calls == []
    assert consume_degraded_reason() is None

    resumed = await handle.graph.ainvoke(Command(resume={'decisions': [{'type': 'approve'}]}), config=config)

    assert len(calls) == 1
    assert resumed['messages'][-1].content == 'после подтверждения'
    assert consume_degraded_reason() is None
