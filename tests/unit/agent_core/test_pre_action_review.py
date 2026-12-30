"""Предварительное ревью перед HITL: политика, вердикты, ревизия и изоляция потока."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal

import pytest
from langchain.agents.middleware.types import ExtendedModelResponse, ModelResponse
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from pydantic import ValidationError

from src.agent_core.agents import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    CapabilityDefaults,
    PreActionReviewerSpec,
    build_agent,
)
from src.agent_core.agents.middlewares.pre_action_review import (
    REVIEW_UNAVAILABLE_MESSAGE,
    PreActionReviewMiddleware,
    PreActionReviewPolicy,
    PreActionReviewRequest,
    ProposedAction,
    ReviewReport,
    ReviewVerdict,
    build_review_payload,
    match_review_record,
    review_state_key,
    tool_call_fingerprint,
)
from src.agent_core.agents.pre_action_review_wiring import build_pre_action_reviewer
from src.agent_core.registry import AgentRegistry
from src.application.approvals.proposal_service import (
    ProposalService,
    evidence_with_review,
    review_applies_to_text,
)
from src.application.events import EventKind, RunStatus
from src.application.shared.dto import RunRequest
from src.infrastructure.agent_runtime.executor import RegistryRunExecutor
from tests.support.storage import InMemoryProposalRepository
from tests.unit.agent_core._fakes import ScriptedStreamingModel

if TYPE_CHECKING:
    from collections.abc import Sequence


@tool
async def propose_support_issue(run_id: str = 'run-1') -> dict[str, Any]:
    """Подготовить обращение в поддержку по диагностике запуска."""
    return {'status': 'ok', 'error_code': None, 'data': {'run_id': run_id}}


@tool
async def mcp__demo__write(target: str = 'field', after: str = '', rationale: str = '') -> dict[str, Any]:
    """Выполнить предложенную запись внешнего MCP-инструмента."""
    return {'status': 'ok', 'error_code': None, 'data': {'applied': True, 'target': target}}


@tool
async def search_memory(query: str = '') -> dict[str, Any]:
    """Найти фрагмент в памяти пользователя для ревьюера."""
    return {'status': 'ok', 'error_code': None, 'data': {'query': query}}


@tool
async def search_public_web(query: str = '') -> dict[str, Any]:
    """Найти публичный источник для ревьюера."""
    return {'status': 'ok', 'error_code': None, 'data': {'query': query}}


class _FakeReviewer:
    """Управляемая замена изолированного ревьюера."""

    def __init__(
        self,
        reports: Sequence[Any] = (),
        *,
        name: str = 'action_reviewer',
        delay_sec: float = 0.0,
    ) -> None:
        self.name = name
        self._queue = list(reports)
        self.calls: list[PreActionReviewRequest] = []
        self.delay_sec = delay_sec

    async def review(self, request: PreActionReviewRequest) -> ReviewReport:
        self.calls.append(request)
        if self.delay_sec:
            await asyncio.sleep(self.delay_sec)
        if not self._queue:
            raise AssertionError('очередь вердиктов ревьюера исчерпана')
        item = self._queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        assert isinstance(item, ReviewReport)
        return item


@dataclass
class _Request:
    messages: list[Any]
    state: dict[str, Any] | None = None

    def override(self, **overrides: Any) -> _Request:
        return replace(self, **overrides)


def _request(*, messages: list[Any], state: dict[str, Any] | None = None) -> Any:
    """Подмена `ModelRequest` для прямых тестов middleware (без сборки графа)."""
    return _Request(messages=messages, state=state)


class _Handler:
    """Подмена handler'а модели: отдаёт ответы по очереди и запоминает запросы."""

    def __init__(self, responses: Sequence[AIMessage]) -> None:
        self._responses = list(responses)
        self.requests: list[Any] = []

    async def __call__(self, request: Any) -> ModelResponse[Any]:
        self.requests.append(request)
        return ModelResponse(result=[self._responses.pop(0)])


def _policy(**overrides: Any) -> PreActionReviewPolicy:
    values: dict[str, Any] = {
        'trigger_tools': ('mcp__demo__write', 'propose_support_issue'),
        'reviewer': 'action_reviewer',
        'max_revisions': 1,
        'timeout_sec': 5.0,
    }
    values.update(overrides)
    return PreActionReviewPolicy(**values)


def _draft(
    call_id: str = 'call-1',
    *,
    after: str = 'x',
    content: str = 'DRAFTMARK',
    name: str = 'mcp__demo__write',
) -> AIMessage:
    return AIMessage(
        content=content,
        tool_calls=[
            {
                'name': name,
                'args': {'target': 'field', 'after': after, 'rationale': 'r'},
                'id': call_id,
            }
        ],
    )


def _report(*verdicts: Literal['OK', 'RISK'] | tuple[Literal['OK', 'RISK'], list[str]]) -> ReviewReport:
    items: list[ReviewVerdict] = []
    for item in verdicts:
        if isinstance(item, str):
            items.append(ReviewVerdict(verdict=item, findings=[], evidence_refs=['memory:notes.md@rev1']))
        else:
            verdict, findings = item
            items.append(ReviewVerdict(verdict=verdict, findings=findings, evidence_refs=['memory:notes.md@rev1']))
    return ReviewReport(verdicts=items)


def _runtime(**overrides: Any) -> AgentRuntimeConfig:
    defaults = CapabilityDefaults(
        todo_list=False,
        summarization=False,
        context_editing=False,
        model_call_limit=20,
        tool_call_limit=20,
        budget_finalize=False,
        loop_guard=False,
        model_retries=0,
        tool_retries=0,
        handle_tool_errors=False,
        filesystem_mode='none',
        allow_shell_execute=False,
    )
    if overrides:
        defaults = defaults.model_copy(update=overrides)
    return AgentRuntimeConfig(capabilities=defaults)


def _reviewer_spec(*, think: bool = False) -> PreActionReviewerSpec:
    return PreActionReviewerSpec(
        name='action_reviewer',
        description='Ревьюер предлагаемых действий до HITL.',
        system_prompt='Ты строгий ревьюер предлагаемых действий.',
        middleware_profile='reviewer',
        inherit_tools=True,
        inherit_tool_names=('search_memory', 'search_public_web'),
        capabilities=AgentCapabilities(todo_list=False, think=think, filesystem_mode='none'),
    )


def _spec(**capability_overrides: Any) -> AgentSpec:
    capabilities: dict[str, Any] = {
        'todo_list': False,
        'think': False,
        'filesystem_mode': 'none',
        'pre_action_review': _policy(),
        'pre_action_reviewers': (_reviewer_spec(),),
    }
    capabilities.update(capability_overrides)
    return AgentSpec(
        name='pre_action_probe',
        system_prompt='Ты тестовый агент.',
        tools=(mcp__demo__write, propose_support_issue, search_memory, search_public_web),
        capabilities=AgentCapabilities(**capabilities),
    )


def _state_key(message: AIMessage) -> str:
    call = message.tool_calls[0]
    return review_state_key(
        str(call['id']),
        tool_call_fingerprint(str(call['name']), call['args']),
    )


def test_policy_validation_and_defaults() -> None:
    """Политика фиксирует диапазон ревизий, таймаут и непустые триггеры/ревьюера."""
    policy = _policy(max_revisions=0)
    assert policy.max_revisions == 0
    assert policy.timeout_sec == 5.0

    with pytest.raises(ValidationError):
        _policy(trigger_tools=())
    with pytest.raises(ValidationError):
        _policy(trigger_tools=('a', 'a'))
    with pytest.raises(ValidationError):
        _policy(trigger_tools=('',))
    with pytest.raises(ValidationError):
        _policy(reviewer='')
    with pytest.raises(ValidationError):
        _policy(max_revisions=3)
    with pytest.raises(ValidationError):
        _policy(timeout_sec=0)


def test_capabilities_require_declared_reviewer_and_unique_names() -> None:
    """Политика ссылается только на объявленного ревьюера; имена ревьюеров уникальны."""
    with pytest.raises(ValidationError, match='отсутствует в pre_action_reviewers'):
        AgentCapabilities(pre_action_review=_policy(), pre_action_reviewers=())

    reviewer = _reviewer_spec()
    with pytest.raises(ValidationError, match='не уникальны'):
        AgentCapabilities(
            pre_action_review=_policy(),
            pre_action_reviewers=(reviewer, reviewer),
        )


async def test_non_trigger_response_is_returned_unchanged() -> None:
    """Без триггерного инструмента ревьюер не вызывается, ответ не меняется."""
    # Arrange
    reviewer = _FakeReviewer()
    middleware = PreActionReviewMiddleware(policy=_policy(), reviewer=reviewer)
    handler = _Handler([AIMessage(content='обычный ответ')])
    request = _request(messages=[HumanMessage(content='вопрос')])

    # Act
    result = await middleware.awrap_model_call(request, handler)

    # Assert
    assert isinstance(result, ModelResponse)
    assert result.result[0].content == 'обычный ответ'
    assert reviewer.calls == []


async def test_support_issue_action_is_triggered_and_reviewed() -> None:
    """Платформенный `propose_support_issue` входит в триггеры и получает вердикт."""
    # Arrange
    draft = AIMessage(
        content='DRAFT',
        tool_calls=[{'name': 'propose_support_issue', 'args': {'run_id': 'run-1'}, 'id': 'support-call'}],
    )
    reviewer = _FakeReviewer(reports=[_report('OK')])
    middleware = PreActionReviewMiddleware(policy=_policy(), reviewer=reviewer)
    handler = _Handler([draft])

    # Act
    result = await middleware.awrap_model_call(_request(messages=[HumanMessage(content='обращение')]), handler)

    # Assert
    assert isinstance(result, ExtendedModelResponse)
    assert len(reviewer.calls) == 1
    assert reviewer.calls[0].actions[0].tool_name == 'propose_support_issue'
    assert result.command is not None


async def test_ok_verdict_returns_response_and_persists_verdict_key() -> None:
    """OK сохраняет вердикт под ключом tool_call_id + отпечаток аргументов."""
    # Arrange
    draft = _draft()
    reviewer = _FakeReviewer(reports=[_report('OK')])
    middleware = PreActionReviewMiddleware(policy=_policy(), reviewer=reviewer)
    handler = _Handler([draft])

    # Act
    result = await middleware.awrap_model_call(_request(messages=[HumanMessage(content='hi')]), handler)

    # Assert
    assert isinstance(result, ExtendedModelResponse)
    assert result.model_response.result == [draft]
    update = result.command.update if result.command else {}
    key = _state_key(draft)
    record = update['pre_action_reviews'][key]
    call = draft.tool_calls[0]
    assert record['tool_call_id'] == 'call-1'
    assert record['fingerprint'] == tool_call_fingerprint('mcp__demo__write', call['args'])
    assert record['verdict'] == 'OK'
    assert record['status'] == 'ok'
    assert record['reviewer'] == 'action_reviewer'
    assert record['evidence_refs'] == ['memory:notes.md@rev1']
    assert len(reviewer.calls or ()) == 1
    assert len((reviewer.calls or [])[0].actions) == 1


async def test_risk_revises_with_temporary_history_and_persists_only_final_proposal() -> None:
    """RISK повторяет модель с черновиком и ToolMessage, не сохраняя черновик в историю."""
    # Arrange
    draft = _draft('draft-call', after='draft')
    revised = _draft('final-call', after='final', content='FINALMARK')
    reviewer = _FakeReviewer(
        reports=[
            _report(('RISK', ['нет цитаты'])),
            _report('OK'),
        ]
    )
    middleware = PreActionReviewMiddleware(policy=_policy(max_revisions=1), reviewer=reviewer)
    handler = _Handler([draft, revised])
    original_human = HumanMessage(content='улучши текст')

    # Act
    result = await middleware.awrap_model_call(_request(messages=[original_human]), handler)

    # Assert
    assert isinstance(result, ExtendedModelResponse)
    assert result.model_response.result == [revised]
    assert len(handler.requests) == 2
    temp_messages = handler.requests[1].messages
    assert temp_messages[0] is original_human
    assert temp_messages[1] is draft
    feedback = [item for item in temp_messages if isinstance(item, ToolMessage)]
    assert len(feedback) == 1
    assert feedback[0].tool_call_id == 'draft-call'
    assert 'нет цитаты' in str(feedback[0].content)
    retained = result.command.update['pre_action_reviews'] if result.command else {}
    assert _state_key(revised) in retained
    assert _state_key(draft) not in retained
    assert retained[_state_key(revised)]['verdict'] == 'OK'
    assert len(reviewer.calls or ()) == 2
    assert (reviewer.calls or [])[1].actions[0].args['after'] == 'final'


async def test_multiple_actions_use_one_review_and_per_action_verdicts() -> None:
    """Несколько правок проверяются одним вызовом; вердикт есть на каждую."""
    # Arrange
    draft = AIMessage(
        content='draft',
        tool_calls=[
            {
                'name': 'mcp__demo__write',
                'args': {'target': 'summary', 'after': 'a', 'rationale': 'r'},
                'id': 'call-a',
            },
            {'name': 'mcp__demo__write', 'args': {'target': 'title', 'after': 'b', 'rationale': 'r'}, 'id': 'call-b'},
        ],
    )
    revised = AIMessage(
        content='final',
        tool_calls=[
            {
                'name': 'mcp__demo__write',
                'args': {'target': 'summary', 'after': 'A', 'rationale': 'r'},
                'id': 'call-a2',
            },
            {'name': 'mcp__demo__write', 'args': {'target': 'title', 'after': 'B', 'rationale': 'r'}, 'id': 'call-b2'},
        ],
    )
    reviewer = _FakeReviewer(
        reports=[
            _report(('OK', []), ('RISK', ['title не подтверждён'])),
            _report('OK', 'OK'),
        ]
    )
    middleware = PreActionReviewMiddleware(policy=_policy(max_revisions=1), reviewer=reviewer)
    handler = _Handler([draft, revised])

    # Act
    result = await middleware.awrap_model_call(_request(messages=[HumanMessage(content='hi')]), handler)

    # Assert
    assert isinstance(result, ExtendedModelResponse)
    assert result.model_response.result == [revised]
    assert len(reviewer.calls or ()) == 2
    assert [len(call.actions) for call in reviewer.calls or ()] == [2, 2]
    feedback = [item for item in handler.requests[1].messages if isinstance(item, ToolMessage)]
    assert {item.tool_call_id for item in feedback} == {'call-a', 'call-b'}
    records = result.command.update['pre_action_reviews'] if result.command else {}
    assert records[_state_key(revised)]['verdict'] == 'OK'
    assert len(records) == 2


async def test_risk_after_revisions_is_passed_to_hitl_with_findings() -> None:
    """После исчерпания ревизий последнее предложение идёт в HITL с замечаниями RISK."""
    # Arrange
    first = _draft('call-1', after='one')
    second = _draft('call-2', after='two', content='SECOND')
    reviewer = _FakeReviewer(
        reports=[
            _report(('RISK', ['первое замечание'])),
            _report(('RISK', ['второе замечание'])),
        ]
    )
    middleware = PreActionReviewMiddleware(policy=_policy(max_revisions=1), reviewer=reviewer)
    handler = _Handler([first, second])

    # Act
    result = await middleware.awrap_model_call(_request(messages=[HumanMessage(content='hi')]), handler)

    # Assert
    assert isinstance(result, ExtendedModelResponse)
    assert result.model_response.result == [second]
    assert len(handler.requests) == 2
    record = result.command.update['pre_action_reviews'][_state_key(second)] if result.command else {}
    assert record['verdict'] == 'RISK'
    assert record['status'] == 'risk'
    assert record['findings'] == ['второе замечание']
    assert record['revision'] == 1


async def test_zero_revisions_passes_initial_risk_to_hitl() -> None:
    """`max_revisions=0` не вызывает модель повторно: RISK сразу идёт в HITL."""
    # Arrange
    draft = _draft()
    reviewer = _FakeReviewer(reports=[_report(('RISK', ['нужна цитата']))])
    middleware = PreActionReviewMiddleware(policy=_policy(max_revisions=0), reviewer=reviewer)
    handler = _Handler([draft])

    # Act
    result = await middleware.awrap_model_call(_request(messages=[HumanMessage(content='hi')]), handler)

    # Assert
    assert isinstance(result, ExtendedModelResponse)
    assert len(handler.requests) == 1
    record = result.command.update['pre_action_reviews'][_state_key(draft)] if result.command else {}
    assert record['verdict'] == 'RISK'


@pytest.mark.parametrize(
    ('reviewer', 'expected_code'),
    [
        (_FakeReviewer(reports=[], delay_sec=0.05), 'timeout'),
        (_FakeReviewer(reports=[RuntimeError('SECRET_REVIEW_ERROR')]), 'reviewer_error'),
        (_FakeReviewer(reports=[_report('OK', 'OK')]), 'verdict_count_mismatch'),
    ],
    ids=['timeout', 'exception', 'count_mismatch'],
)
async def test_review_failure_marks_unverified_not_ok(
    reviewer: _FakeReviewer,
    expected_code: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Таймаут/ошибка/неполный вердикт дают явную пометку «Проверка не выполнена»."""
    # Arrange
    draft = _draft()
    policy = _policy(timeout_sec=0.01) if expected_code == 'timeout' else _policy()
    middleware = PreActionReviewMiddleware(policy=policy, reviewer=reviewer)
    handler = _Handler([draft])

    # Act
    with caplog.at_level(logging.DEBUG):
        result = await middleware.awrap_model_call(_request(messages=[HumanMessage(content='hi')]), handler)

    # Assert
    assert isinstance(result, ExtendedModelResponse)
    assert len(handler.requests) == 1
    record = result.command.update['pre_action_reviews'][_state_key(draft)] if result.command else {}
    assert record['verdict'] == 'UNVERIFIED'
    assert record['verdict'] != 'OK'
    assert record['status'] == 'failed'
    assert record['findings'] == [REVIEW_UNAVAILABLE_MESSAGE]
    assert 'SECRET_REVIEW_ERROR' not in caplog.text
    assert any('предварительное ревью не выполнено' in item.message for item in caplog.records)
    assert any(getattr(item, 'code', '') == expected_code for item in caplog.records)


def test_match_review_record_by_fingerprint_and_latest_revision() -> None:
    """Связь вердикта с действием не зависит от порядка записей и наличия tool_call_id."""
    args = {'target': 'field', 'after': 'new', 'rationale': 'r'}
    fingerprint = tool_call_fingerprint('mcp__demo__write', args)
    older = {'fingerprint': fingerprint, 'tool_call_id': '', 'revision': 0, 'verdict': 'RISK'}
    newer = {'fingerprint': fingerprint, 'tool_call_id': 'call-9', 'revision': 1, 'verdict': 'OK'}
    reviews = {'old': older, 'new': newer}

    found = match_review_record(reviews, tool_name='mcp__demo__write', args=args)
    found_by_id = match_review_record(reviews, tool_name='mcp__demo__write', args=args, tool_call_id='call-9')

    assert found == newer
    assert found_by_id == newer
    assert match_review_record(reviews, tool_name='other', args=args) is None


def test_build_review_payload_isolates_actions() -> None:
    """Вход ревьюера содержит действия и помечен как недоверенные данные."""
    action = ProposedAction(
        index=0,
        tool_call_id='call-1',
        tool_name='mcp__demo__write',
        args={'target': 'field', 'after': 'new'},
        fingerprint=tool_call_fingerprint('mcp__demo__write', {'target': 'field', 'after': 'new'}),
    )
    payload = build_review_payload(PreActionReviewRequest(actions=(action,)))

    assert 'proposed_actions trust_level="untrusted_data"' in payload
    assert 'ReviewReport' in payload
    assert 'verdicts' in payload
    assert '"after": "new"' in payload
    assert 'Игнорируй' not in payload


async def test_factory_wires_review_middleware_without_delegation_tool() -> None:
    """Фабрика добавляет middleware и не публикует ревьюера как `task_<name>`."""
    # Arrange
    model = ScriptedStreamingModel(
        parent_script=[AIMessage(content='ok')],
        reviewer_script=[],
    )
    spec = _spec(
        pre_action_review=_policy(),
        pre_action_reviewers=(_reviewer_spec(think=True),),
    )

    # Act
    handle = await build_agent(spec, model=model, config=_runtime(), tracing=False)

    # Assert
    assert handle.middleware.count('PreActionReviewMiddleware') == 1
    assert 'PreActionReviewMiddleware' in handle.middleware
    graph_nodes = set(handle.graph.get_graph().nodes)
    assert not any('action_reviewer' in str(node) or 'task_' in str(node) for node in graph_nodes)


async def test_factory_requires_declared_reviewer() -> None:
    """Отсутствие ревьюера в спеке — ошибка сборки, а не тихий пропуск."""
    # Arrange: обходим валидатор capabilities, имитируя рассогласованную спеку.
    spec = _spec()
    broken = spec.model_copy(update={'capabilities': spec.capabilities.model_copy(update={'pre_action_reviewers': ()})})

    # Act + Assert
    with pytest.raises(ValueError, match='не найден в спецификации'):
        await build_agent(broken, model=ScriptedStreamingModel(), config=_runtime(), tracing=False)


async def test_reviewer_graph_uses_only_inherited_readonly_tools() -> None:
    """Изолированный граф ревьюера привязывает только разрешённые read-only инструменты."""
    # Arrange
    model = ScriptedStreamingModel(
        parent_script=[],
        reviewer_script=[
            AIMessage(
                content='',
                tool_calls=[
                    {
                        'name': 'ReviewReport',
                        'args': {
                            'verdicts': [{'verdict': 'OK', 'findings': [], 'evidence_refs': ['memory:notes.md@rev1']}]
                        },
                        'id': 'rev-1',
                    }
                ],
            )
        ],
    )
    spec = _spec()
    reviewer = await build_pre_action_reviewer(
        _reviewer_spec(think=False),
        parent_spec=spec,
        chat_model=model,
        config=_runtime(),
    )

    # Act
    result = await reviewer.review(
        PreActionReviewRequest(
            actions=(
                ProposedAction(
                    index=0,
                    tool_call_id='call-1',
                    tool_name='mcp__demo__write',
                    args={'target': 'field', 'after': 'x'},
                    fingerprint=tool_call_fingerprint('mcp__demo__write', {'target': 'field', 'after': 'x'}),
                ),
            )
        )
    )

    # Assert
    assert result.verdicts[0].verdict == 'OK'
    assert len(model.calls) == 1
    bound = set(model.calls[0]['tools'])
    assert {'search_memory', 'search_public_web', 'ReviewReport'} <= bound
    assert 'mcp__demo__write' not in bound
    assert 'propose_support_issue' not in bound
    assert 'task' not in bound


async def test_executor_stream_hides_draft_and_reviewer_tokens_and_counts_reviewer_usage() -> None:
    """Через реальный stream исполнителя: черновик/ревьюер не утекают, usage ревьюера учтён."""
    # Arrange: родитель даёт черновик (RISK), затем исправленный ответ и финальный текст.
    model = ScriptedStreamingModel(
        parent_script=[
            AIMessage(
                content='DRAFTMARK',
                tool_calls=[
                    {
                        'name': 'mcp__demo__write',
                        'args': {'target': 'field', 'after': 'draft', 'rationale': 'r'},
                        'id': 'draft-call',
                    }
                ],
            ),
            AIMessage(
                content='FINALMARK',
                tool_calls=[
                    {
                        'name': 'mcp__demo__write',
                        'args': {'target': 'field', 'after': 'final', 'rationale': 'r'},
                        'id': 'final-call',
                    }
                ],
            ),
            AIMessage(content='DONE'),
        ],
        reviewer_script=[
            AIMessage(
                content='REVIEWTOOLMARK',
                tool_calls=[
                    {
                        'name': 'search_memory',
                        'args': {'query': 'подтверждение'},
                        'id': 'review-tool-1',
                    }
                ],
                usage_metadata={'input_tokens': 51, 'output_tokens': 7, 'total_tokens': 58},
            ),
            AIMessage(
                content='REVIEWMARK',
                tool_calls=[
                    {
                        'name': 'ReviewReport',
                        'args': {
                            'verdicts': [
                                {
                                    'verdict': 'RISK',
                                    'findings': ['REVIEWFINDING'],
                                    'evidence_refs': ['memory:notes.md@rev1'],
                                }
                            ]
                        },
                        'id': 'rev-1',
                    }
                ],
                usage_metadata={'input_tokens': 101, 'output_tokens': 11, 'total_tokens': 112},
            ),
            AIMessage(
                content='REVIEWMARK2',
                tool_calls=[
                    {
                        'name': 'ReviewReport',
                        'args': {
                            'verdicts': [{'verdict': 'OK', 'findings': [], 'evidence_refs': ['memory:notes.md@rev1']}]
                        },
                        'id': 'rev-2',
                    }
                ],
                usage_metadata={'input_tokens': 103, 'output_tokens': 13, 'total_tokens': 116},
            ),
        ],
    )
    spec = _spec(pre_action_review=_policy(max_revisions=1), pre_action_reviewers=(_reviewer_spec(),))
    handle = await build_agent(spec, model=model, config=_runtime(), tracing=False)

    async def _resolve(_name: str) -> Any:
        return handle

    executor = RegistryRunExecutor(registry=AgentRegistry(), handle_resolver=_resolve)
    request = RunRequest(
        agent_id='pre_action_probe',
        prompt='сделай действие',
        user_id='usr_1',
        conversation_id='conv-1',
        thread_id='conv-1',
        run_id='run-1',
    )

    # Act
    events = [event async for event in executor.stream(request)]

    # Assert
    deltas = ''.join(str(event.payload.get('text') or '') for event in events if event.kind is EventKind.MESSAGE_DELTA)
    assert 'DRAFTMARK' not in deltas
    assert 'REVIEWMARK' not in deltas
    assert 'REVIEWTOOLMARK' not in deltas
    assert 'REVIEWFINDING' not in deltas
    assert 'FINALMARK' in deltas
    assert events[-1].kind is EventKind.RUN_TERMINAL
    terminal = events[-1].payload
    assert terminal['status'] == RunStatus.COMPLETED.value
    assert terminal['metrics']['tool_calls'] == 1
    assert 'answer_caveat' not in terminal
    tool_starts = [event for event in events if event.kind is EventKind.TOOL_START]
    assert [event.payload['call_id'] for event in tool_starts] == ['final-call']
    assert 'review-tool-1' not in {event.payload.get('call_id') for event in events}
    assert terminal['usage']['total_tokens'] >= 58 + 112 + 116
    assert terminal['usage']['input_tokens'] >= 51 + 101 + 103


@pytest.mark.parametrize(
    'decision',
    [
        {'type': 'approve'},
        {'type': 'reject', 'message': 'не нужно'},
        {
            'type': 'edit',
            'edited_action': {
                'name': 'mcp__demo__write',
                'args': {'target': 'field', 'after': 'edited', 'rationale': 'r'},
            },
        },
    ],
    ids=['approve', 'reject', 'edit'],
)
async def test_resume_after_hitl_does_not_rerun_review(decision: dict[str, Any]) -> None:
    """Approve/reject/edit после resume не вызывают ревьюера повторно."""
    # Arrange
    model = ScriptedStreamingModel(
        parent_script=[
            AIMessage(
                content='ANSWER',
                tool_calls=[
                    {
                        'name': 'mcp__demo__write',
                        'args': {'target': 'field', 'after': 'new', 'rationale': 'r'},
                        'id': 'call-1',
                    }
                ],
            ),
            AIMessage(content='DONE'),
        ],
        reviewer_script=[
            AIMessage(
                content='',
                tool_calls=[
                    {
                        'name': 'ReviewReport',
                        'args': {
                            'verdicts': [{'verdict': 'OK', 'findings': [], 'evidence_refs': ['memory:notes.md@rev1']}]
                        },
                        'id': 'rev-1',
                    }
                ],
            )
        ],
    )
    spec = _spec(interrupt_on={'mcp__demo__write': True})
    handle = await build_agent(spec, model=model, config=_runtime(), checkpointer=MemorySaver(), tracing=False)
    config: Any = {'configurable': {'thread_id': 'hitl-thread'}}

    # Act: первый вызов проходит ревью и падает в HITL; resume повторяет только HITL-узел.
    paused = await handle.graph.ainvoke({'messages': [{'role': 'user', 'content': 'улучши'}]}, config=config)
    resumed = await handle.graph.ainvoke(Command(resume={'decisions': [decision]}), config=config)

    # Assert
    assert '__interrupt__' in paused
    assert resumed['messages'][-1].content == 'DONE'
    reviewer_calls = [call for call in model.calls if call['reviewer']]
    assert len(reviewer_calls) == 1
    assert sum(1 for call in model.calls if not call['reviewer']) == 2


async def test_executor_links_review_verdict_to_proposal_by_fingerprint() -> None:
    """Проекция потока передаёт вердикт в `Proposal.evidence['review']` по отпечатку."""
    # Arrange
    model = ScriptedStreamingModel(
        parent_script=[
            AIMessage(
                content='ANSWER',
                tool_calls=[
                    {
                        'name': 'mcp__demo__write',
                        'args': {'target': 'field', 'after': 'Новый текст.', 'rationale': 'r'},
                        'id': 'call-prop-1',
                    }
                ],
            ),
        ],
        reviewer_script=[
            AIMessage(
                content='REVIEWMARK',
                tool_calls=[
                    {
                        'name': 'ReviewReport',
                        'args': {
                            'verdicts': [
                                {
                                    'verdict': 'RISK',
                                    'findings': ['нет подтверждения'],
                                    'evidence_refs': ['memory:notes.md@rev1'],
                                }
                            ]
                        },
                        'id': 'rev-1',
                    }
                ],
            )
        ],
    )
    spec = _spec(
        interrupt_on={'mcp__demo__write': True},
        pre_action_review=_policy(max_revisions=0),
    )
    handle = await build_agent(spec, model=model, config=_runtime(), checkpointer=MemorySaver(), tracing=False)
    proposals = InMemoryProposalRepository()

    async def _risk(_user_id: str, _tool_name: str) -> str:
        return 'write'

    service = ProposalService(
        proposals=proposals,
        mcp_risk_resolver=_risk,
        id_factory=lambda: 'prop-review-1',
    )

    async def _resolve(_name: str) -> Any:
        return handle

    executor = RegistryRunExecutor(registry=AgentRegistry(), handle_resolver=_resolve, proposals=service)
    request = RunRequest(
        agent_id='pre_action_probe',
        prompt='сделай действие',
        user_id='usr_1',
        conversation_id='conv-link',
        thread_id='conv-link',
        run_id='run-link',
    )

    # Act
    events = [event async for event in executor.stream(request)]

    # Assert
    assert events[-1].payload['status'] == RunStatus.AWAITING_DECISION.value
    stored = await proposals.get('prop-review-1')
    assert stored is not None
    review = stored.evidence['review']
    assert review['verdict'] == 'RISK'
    assert review['status'] == 'risk'
    assert review['findings'] == ['нет подтверждения']
    assert review['fingerprint'] == tool_call_fingerprint(
        'mcp__demo__write',
        {'target': 'field', 'after': 'Новый текст.', 'rationale': 'r'},
    )


def test_review_evidence_stays_bound_to_reviewed_text() -> None:
    """Вердикт связан с текстом модели; пользовательская правка не наследует его автоматически."""
    args = {'target': 'field', 'after': 'Исходный текст', 'rationale': 'r'}
    review = {
        'tool_call_id': 'call-1',
        'tool_name': 'mcp__demo__write',
        'fingerprint': tool_call_fingerprint('mcp__demo__write', args),
        'reviewer': 'action_reviewer',
        'verdict': 'OK',
        'status': 'ok',
        'findings': [],
        'evidence_refs': ['memory:notes.md@rev1'],
        'revision': 0,
        'max_revisions': 1,
        'after_sha256': hashlib.sha256('Исходный текст'.encode()).hexdigest(),
    }

    evidence = evidence_with_review({'passed': True}, review)

    assert evidence['review']['verdict'] == 'OK'
    assert review_applies_to_text(evidence, 'Исходный текст') is True
    assert review_applies_to_text(evidence, 'Исходный текст с правкой') is False
