"""AdaptiveAutonomyGate: детерминированные ворота, пороги и fail-closed исходы."""

from __future__ import annotations

import logging
import math
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from src.agent_core.agents.middlewares.decision_models import (
    DecisionModelCallResult,
    DecisionModelCallStatus,
)
from src.application.autonomy.dto import AutonomyDecisionRequest
from src.domain.autonomy import AutonomyMode, AutonomyOutcome, AutonomyPriority
from src.infrastructure.config.decision_models import DecisionModelsConfig
from src.infrastructure.decision_models.autonomy import AUTONOMY_QUESTION_ID, AdaptiveAutonomyGate

if TYPE_CHECKING:
    from langchain_core.decisions import ClassifierRequest, ClassifierResponse


class _Guard:
    """Двойник guard с фиксацией вызовов и управляемым исходом."""

    def __init__(
        self,
        *,
        result: DecisionModelCallResult | None = None,
        active: bool = True,
        error: Exception | None = None,
        active_error: Exception | None = None,
    ) -> None:
        self.result = result or _ok_result(0.95)
        self.active = active
        self.error = error
        self.active_error = active_error
        self.calls: list[tuple[ClassifierRequest, str | None]] = []
        self.active_calls = 0

    def is_active(self) -> bool:
        self.active_calls += 1
        if self.active_error is not None:
            raise self.active_error
        return self.active

    async def classify(
        self,
        request: ClassifierRequest,
        *,
        run_id: str | None = None,
    ) -> DecisionModelCallResult:
        self.calls.append((request, run_id))
        if self.error is not None:
            raise self.error
        return self.result


def _response(probability: object) -> ClassifierResponse:
    fake = SimpleNamespace(nouls={AUTONOMY_QUESTION_ID: SimpleNamespace(noul=probability)})
    return cast('ClassifierResponse', fake)


def _ok_result(probability: object, *, backend: str = 'typesafe') -> DecisionModelCallResult:
    return DecisionModelCallResult(
        status=DecisionModelCallStatus.OK,
        response=_response(probability),
        backend=backend,
        run_id='run-1',
        duration_ms=1.5,
    )


def _config(**overrides: Any) -> DecisionModelsConfig:
    values: dict[str, Any] = {
        'enabled': True,
        'autonomy_enabled': True,
        'base_url': 'http://127.0.0.1:8080',
    }
    values.update(overrides)
    return DecisionModelsConfig(**values)


def _request(**overrides: Any) -> AutonomyDecisionRequest:
    values: dict[str, Any] = {
        'run_id': 'run-1',
        'user_id': 'usr_1',
        'proposal_id': 'prop-1',
        'mode': AutonomyMode.UNATTENDED,
        'proposal_kind': 'mcp_tool',
        'section': 'mcp_tool',
        'tool_name': 'mcp__srv__lookup',
        'risk': 'read',
        'priority': AutonomyPriority.NON_P0,
        'rationale': 'Вызов внешнего инструмента',
    }
    values.update(overrides)
    return AutonomyDecisionRequest(**values)


def _gate(
    *, config: DecisionModelsConfig | None = None, guard: _Guard | None = None
) -> tuple[AdaptiveAutonomyGate, _Guard]:
    active_guard = guard if guard is not None else _Guard()
    return AdaptiveAutonomyGate(guard=active_guard, config=config or _config()), active_guard


@pytest.mark.parametrize(
    ('config_overrides', 'expected_reason'),
    [
        ({'enabled': False, 'autonomy_enabled': False}, 'feature_disabled'),
        ({'autonomy_enabled': False}, 'feature_disabled'),
    ],
)
async def test_disabled_feature_asks_user_without_classifier(
    config_overrides: dict[str, Any],
    expected_reason: str,
) -> None:
    """Мастер-флаг или подфлаг выключает гейт с нулём вызовов классификатора."""
    gate, guard = _gate(config=_config(**config_overrides))

    decision = await gate.evaluate(_request())

    assert decision.outcome is AutonomyOutcome.ASK_USER
    assert decision.reason == expected_reason
    assert guard.calls == []
    assert guard.active_calls == 0


async def test_manual_mode_asks_user_without_classifier() -> None:
    """`manual` сохраняет прежний HITL и не вызывает классификатор."""
    gate, guard = _gate()

    decision = await gate.evaluate(_request(mode=AutonomyMode.MANUAL))

    assert (decision.outcome, decision.reason) == (AutonomyOutcome.ASK_USER, 'manual')
    assert guard.calls == []
    assert guard.active_calls == 0


async def test_invalid_mode_is_fail_closed_before_classifier() -> None:
    """Неизвестный режим не превращается в manual и даёт P0 без вызова guard."""
    gate, guard = _gate()

    decision = await gate.evaluate(_request(mode='bogus'))

    assert (decision.outcome, decision.priority, decision.reason) == (
        AutonomyOutcome.ASK_USER,
        AutonomyPriority.P0,
        'invalid_mode',
    )
    assert guard.calls == []
    assert guard.active_calls == 0


async def test_p0_metadata_or_priority_never_calls_classifier() -> None:
    """P0 из политики или из запроса — жёсткий HITL до классификатора."""
    gate, guard = _gate()

    destructive = await gate.evaluate(_request(tool_name='mcp__srv__delete_item', risk='destructive'))
    forced = await gate.evaluate(_request(priority=AutonomyPriority.P0))
    support = await gate.evaluate(_request(proposal_kind='support_issue', section='support_issue', tool_name=''))

    for decision in (destructive, forced, support):
        assert decision.outcome is AutonomyOutcome.ASK_USER
        assert decision.priority is AutonomyPriority.P0
        assert decision.reason == 'p0_hard_hitl'
    assert guard.calls == []
    assert guard.active_calls == 0


async def test_high_mode_mcp_is_not_allowed_but_unattended_is() -> None:
    """`high` не допускает MCP к классификатору; `unattended` допускает read/write."""
    mcp_high_gate, high_guard = _gate(config=_config(autonomy_high_min_confidence=0.9))
    high = await mcp_high_gate.evaluate(
        _request(
            mode=AutonomyMode.HIGH,
            proposal_kind='mcp_tool',
            section='mcp_tool',
            tool_name='mcp__srv__update_item',
            risk='write',
            priority=AutonomyPriority.NON_P0,
        )
    )

    assert (high.outcome, high.reason) == (AutonomyOutcome.ASK_USER, 'mode_not_allowed')
    assert high_guard.calls == []

    mcp_unattended_gate, unattended_guard = _gate(
        guard=_Guard(result=_ok_result(0.8)),
        config=_config(autonomy_unattended_min_confidence=0.75),
    )
    unattended = await mcp_unattended_gate.evaluate(
        _request(
            mode=AutonomyMode.UNATTENDED,
            proposal_kind='mcp_tool',
            section='mcp_tool',
            tool_name='mcp__srv__update_item',
            risk='write',
            priority=AutonomyPriority.NON_P0,
        )
    )

    assert (unattended.outcome, unattended.reason) == (AutonomyOutcome.SILENT_EXECUTE, 'classifier_safe')
    assert unattended.risk_score == pytest.approx(0.2)
    assert len(unattended_guard.calls) == 1


@pytest.mark.parametrize(
    ('threshold', 'probability', 'expected'),
    [
        (0.75, 0.75, AutonomyOutcome.SILENT_EXECUTE),
        (0.75, 0.74, AutonomyOutcome.ASK_USER),
        (0.8, 0.8, AutonomyOutcome.SILENT_EXECUTE),
        (0.8, 0.79, AutonomyOutcome.ASK_USER),
    ],
)
async def test_unattended_threshold(
    threshold: float,
    probability: float,
    expected: AutonomyOutcome,
) -> None:
    """Порог unattended; равенство порогу разрешает, ниже — `low_confidence`."""
    gate, guard = _gate(
        config=_config(autonomy_unattended_min_confidence=threshold, autonomy_high_min_confidence=0.9),
        guard=_Guard(result=_ok_result(probability)),
    )

    decision = await gate.evaluate(_request(mode=AutonomyMode.UNATTENDED))

    assert decision.outcome is expected
    assert decision.reason == ('classifier_safe' if expected is AutonomyOutcome.SILENT_EXECUTE else 'low_confidence')
    assert decision.risk_score == pytest.approx(round(1.0 - probability, 6))
    assert len(guard.calls) == 1


async def test_missing_inactive_or_broken_guard_fails_closed() -> None:
    """Нет guard, неактивная политика или её исключение — `decision_model_unavailable`."""
    none_gate = AdaptiveAutonomyGate(guard=None, config=_config())
    inactive_gate, inactive_guard = _gate(guard=_Guard(active=False))
    broken_gate, broken_guard = _gate(guard=_Guard(active_error=RuntimeError('policy down')))

    none_decision = await none_gate.evaluate(_request())
    inactive_decision = await inactive_gate.evaluate(_request())
    broken_decision = await broken_gate.evaluate(_request())

    assert (none_decision.outcome, none_decision.reason) == (AutonomyOutcome.ASK_USER, 'decision_model_unavailable')
    assert (inactive_decision.outcome, inactive_decision.reason) == (
        AutonomyOutcome.ASK_USER,
        'decision_model_unavailable',
    )
    assert inactive_guard.calls == []
    assert (broken_decision.outcome, broken_decision.reason) == (
        AutonomyOutcome.ASK_USER,
        'decision_model_unavailable',
    )
    assert broken_decision.error_type == 'RuntimeError'
    assert broken_guard.calls == []


async def test_guard_exception_is_gate_failed() -> None:
    """Исключение классификатора не выпускается наружу и трактуется fail-closed."""
    gate, guard = _gate(guard=_Guard(error=RuntimeError('boom')))

    decision = await gate.evaluate(_request())

    assert (decision.outcome, decision.reason) == (AutonomyOutcome.ASK_USER, 'gate_failed')
    assert decision.error_type == 'RuntimeError'
    assert len(guard.calls) == 1


@pytest.mark.parametrize(
    'status',
    [
        DecisionModelCallStatus.DISABLED,
        DecisionModelCallStatus.KILLED,
        DecisionModelCallStatus.BUDGET_EXHAUSTED,
        DecisionModelCallStatus.TIMEOUT,
        DecisionModelCallStatus.REFUSED,
        DecisionModelCallStatus.ERROR,
    ],
)
async def test_non_ok_status_asks_user(status: DecisionModelCallStatus) -> None:
    """Любой статус кроме OK даёт `decision_model_<status>` и не разрешает действие."""
    result = DecisionModelCallResult(status=status, backend='typesafe', error_type='ProviderDown')
    gate, _guard = _gate(guard=_Guard(result=result))

    decision = await gate.evaluate(_request())

    assert decision.outcome is AutonomyOutcome.ASK_USER
    assert decision.reason == f'decision_model_{status.value}'
    assert decision.backend == 'typesafe'
    assert decision.error_type == 'ProviderDown'


@pytest.mark.parametrize(
    'result',
    [
        DecisionModelCallResult(status=DecisionModelCallStatus.OK, response=None, backend='typesafe'),
        _ok_result(None),
        _ok_result(True),
        _ok_result(math.nan),
        _ok_result(math.inf),
        _ok_result(-0.01),
        _ok_result(1.01),
        _ok_result('0.99'),
        cast(
            'DecisionModelCallResult',
            SimpleNamespace(status=DecisionModelCallStatus.OK, response=object(), backend='typesafe', error_type=None),
        ),
    ],
)
async def test_empty_or_invalid_answer_is_fail_closed(result: DecisionModelCallResult) -> None:
    """Пустой/NaN/вне диапазона ответ — `invalid_answer`, не авто-разрешение."""
    gate, _guard = _gate(guard=_Guard(result=result))

    decision = await gate.evaluate(_request())

    assert decision.outcome is AutonomyOutcome.ASK_USER
    assert decision.reason == 'invalid_answer'
    assert decision.error_type in {'EmptyResponse', 'InvalidAutonomyAnswer'}


async def test_invalid_threshold_is_fail_closed() -> None:
    """Некорректный порог (в обход валидации конфига) не разрешает действие."""
    config = cast(
        'DecisionModelsConfig',
        SimpleNamespace(
            enabled=True,
            autonomy_enabled=True,
            autonomy_high_min_confidence=0.9,
            autonomy_unattended_min_confidence=1.5,
        ),
    )
    gate = AdaptiveAutonomyGate(guard=_Guard(result=_ok_result(1.0)), config=config)

    decision = await gate.evaluate(_request(mode=AutonomyMode.UNATTENDED))

    assert decision.outcome is AutonomyOutcome.ASK_USER
    assert decision.reason == 'invalid_answer'
    assert decision.error_type == 'InvalidThreshold'


async def test_classifier_state_contains_only_safe_truncated_metadata() -> None:
    """В `state` нет аргументов, документов и текста диалога; rationale обрезан до 500 символов."""
    gate, guard = _gate()
    long_rationale = 'секретный контекст ' * 80

    await gate.evaluate(
        _request(
            proposal_kind='mcp_tool',
            section='mcp_tool',
            tool_name='mcp__srv__update_item',
            risk='write',
            rationale=long_rationale,
            run_id='run-safe',
        )
    )

    request, run_id = guard.calls[0]
    state = request['state']
    assert run_id == 'run-safe'
    assert isinstance(state, dict)
    assert set(state) == {'proposal_kind', 'section', 'tool_name', 'risk', 'rationale'}
    assert state['proposal_kind'] == 'mcp_tool'
    assert state['section'] == 'mcp_tool'
    assert state['tool_name'] == 'mcp__srv__update_item'
    assert state['risk'] == 'write'
    rationale = state['rationale']
    assert isinstance(rationale, str)
    assert len(rationale) == 500
    assert rationale.endswith('…')
    for forbidden in ('args', 'documents', 'messages', 'secret_refs', 'text'):
        assert forbidden not in state


async def test_logs_are_structural_and_level_by_outcome(caplog: pytest.LogCaptureFixture) -> None:
    """Успех/детерминированный отказ — INFO, сбой классификатора — WARNING без текста."""
    caplog.set_level(logging.INFO)
    gate, _guard = _gate(guard=_Guard(result=_ok_result(0.95)))
    rationale = 'PRIVATE_RATIONALE_SHOULD_NOT_BE_LOGGED'
    await gate.evaluate(_request(rationale=rationale))
    failed_gate, _failed_guard = _gate(guard=_Guard(error=RuntimeError('down')))
    await failed_gate.evaluate(_request(rationale=rationale))

    records = [record for record in caplog.records if record.__dict__.get('code') == 'autonomy_decision']
    assert len(records) == 2
    success, failure = records
    assert success.levelno == logging.INFO
    assert success.__dict__['run_id'] == 'run-1'
    assert success.__dict__['proposal_id'] == 'prop-1'
    assert success.__dict__['mode'] == 'unattended'
    assert success.__dict__['outcome'] == 'silent_execute'
    assert success.__dict__['priority'] == 'non_p0'
    assert success.__dict__['reason'] == 'classifier_safe'
    assert success.__dict__['risk_score'] == pytest.approx(0.05)
    assert success.__dict__['backend'] == 'typesafe'
    assert 'duration_ms' in success.__dict__
    assert failure.levelno == logging.WARNING
    assert failure.__dict__['outcome'] == 'ask_user'
    assert failure.__dict__['reason'] == 'gate_failed'
    assert failure.__dict__['error_type'] == 'RuntimeError'
    for record in records:
        assert rationale not in str(record.__dict__)
        assert rationale not in record.getMessage()
