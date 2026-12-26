"""Auto-mode предложений скиллов: fail-closed гейт и порог риска."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import pytest

from src.agent_core.agents.middlewares.decision_models import (
    DecisionModelCallResult,
    DecisionModelCallStatus,
)
from src.application.memory_workspace.policy import FileMemoryPolicy
from src.application.skill_curator.dto import SkillAutoModeRequest, UserSkillSettings
from src.infrastructure.config.decision_models import DecisionModelsConfig
from src.infrastructure.decision_models.skill_automode import SkillAutoModeGate

if TYPE_CHECKING:
    from langchain_core.decisions import ClassifierRequest, ClassifierResponse

_PROPOSAL_TEXT = 'SECRET_PROPOSAL_TEXT: update skill'


class _Guard:
    def __init__(
        self,
        *,
        result: DecisionModelCallResult | None = None,
        active: bool = True,
        error: Exception | None = None,
    ) -> None:
        self.result = result or _ok_result(0.95)
        self.active = active
        self.error = error
        self.calls: list[tuple[ClassifierRequest, str | None]] = []

    def is_active(self) -> bool:
        return self.active

    async def classify(self, request: ClassifierRequest, *, run_id: str | None = None) -> DecisionModelCallResult:
        self.calls.append((request, run_id))
        if self.error is not None:
            raise self.error
        return self.result


def _response(probability: object) -> ClassifierResponse:
    fake = SimpleNamespace(nouls={'auto_apply_safe': SimpleNamespace(noul=probability)})
    return cast('ClassifierResponse', fake)


def _ok_result(probability: object, *, backend: str = 'typesafe') -> DecisionModelCallResult:
    return DecisionModelCallResult(
        status=DecisionModelCallStatus.OK,
        response=_response(probability),
        backend=backend,
        run_id='job',
        duration_ms=1.5,
    )


def _config(**overrides: Any) -> DecisionModelsConfig:
    values: dict[str, Any] = {
        'enabled': True,
        'skill_automode_enabled': True,
        'skill_automode_max_risk': 0.2,
        'skill_automode_allow_create': False,
        'base_url': 'http://127.0.0.1:8080',
    }
    values.update(overrides)
    return DecisionModelsConfig(**values)


def _policy(**overrides: Any) -> FileMemoryPolicy:
    values: dict[str, Any] = {
        'enabled': True,
        'user_skills_enabled': True,
        'skill_curator_enabled': True,
    }
    values.update(overrides)
    return FileMemoryPolicy(**values)


def _settings(**overrides: Any) -> UserSkillSettings:
    values: dict[str, Any] = {
        'user_id': 'u1',
        'automode_enabled': True,
        'automode_scope': 'patches_only',
        'automode_min_confidence': 0.85,
        'curation_paused': False,
    }
    values.update(overrides)
    return UserSkillSettings(**values)


def _request(**overrides: Any) -> SkillAutoModeRequest:
    values: dict[str, Any] = {
        'job_id': uuid4(),
        'user_id': 'u1',
        'proposal_id': uuid4(),
        'kind': 'update',
        'target_skill_id': 'plan-reliza',
        'proposal_text': _PROPOSAL_TEXT,
        'settings': _settings(),
        'source_count': 1,
        'max_sources': 5,
        'base_matches': True,
        'scanner_allowed': True,
        'tools_changed': False,
        'applied_for_job': 0,
        'max_applied_per_job': 1,
    }
    values.update(overrides)
    return SkillAutoModeRequest(**values)


@dataclass
class _Case:
    gate: SkillAutoModeGate
    guard: _Guard


def _gate(
    *,
    config: DecisionModelsConfig | None = None,
    policy: FileMemoryPolicy | None = None,
    guard: _Guard | None = None,
) -> _Case:
    active_guard = guard or _Guard()
    gate = SkillAutoModeGate(
        guard=active_guard,
        config=config or _config(),
        policy=policy or _policy(),
    )
    return _Case(gate=gate, guard=active_guard)


@pytest.mark.parametrize(
    ('config_overrides', 'policy_overrides', 'settings_overrides', 'expected_reason'),
    [
        ({'enabled': False, 'skill_automode_enabled': False}, {}, {}, 'decision_models_disabled'),
        ({'skill_automode_enabled': False}, {}, {}, 'skill_automode_disabled'),
        ({}, {'enabled': False}, {}, 'file_memory_disabled'),
        ({}, {'user_skills_enabled': False}, {}, 'user_skills_disabled'),
        ({}, {'skill_curator_enabled': False}, {}, 'skill_curator_disabled'),
        ({}, {}, {'automode_enabled': False}, 'user_automode_disabled'),
    ],
)
async def test_feature_flags_disable_auto_mode_without_classifier_call(
    config_overrides: dict[str, Any],
    policy_overrides: dict[str, Any],
    settings_overrides: dict[str, Any],
    expected_reason: str,
) -> None:
    """Мастер-флаги, память, куратор и настройка пользователя выключают auto-mode."""
    case = _gate(config=_config(**config_overrides), policy=_policy(**policy_overrides))

    decision = await case.gate.evaluate(_request(settings=_settings(**settings_overrides)))

    assert decision.auto_mode == 'disabled'
    assert decision.auto_reason == expected_reason
    assert decision.risk_score is None
    assert case.guard.calls == []


async def test_create_requires_allow_create_and_scope_create_and_patch() -> None:
    """Create не проходит без явного флага и scope create_and_patch."""
    not_allowed = _gate(config=_config(skill_automode_allow_create=False))
    blocked = await not_allowed.gate.evaluate(_request(kind='create', target_skill_id=None))
    assert (blocked.auto_mode, blocked.auto_reason) == ('blocked', 'create_not_allowed')
    assert not_allowed.guard.calls == []

    patches_only = _gate(
        config=_config(skill_automode_allow_create=True),
        guard=_Guard(result=_ok_result(0.99)),
    )
    blocked_scope = await patches_only.gate.evaluate(
        _request(kind='create', target_skill_id=None, settings=_settings(automode_scope='patches_only'))
    )
    assert (blocked_scope.auto_mode, blocked_scope.auto_reason) == ('blocked', 'scope_patches_only')
    assert patches_only.guard.calls == []

    allowed = await patches_only.gate.evaluate(
        _request(kind='create', target_skill_id=None, settings=_settings(automode_scope='create_and_patch'))
    )
    assert allowed.auto_mode == 'allowed'
    assert len(patches_only.guard.calls) == 1


@pytest.mark.parametrize(
    ('overrides', 'expected_reason'),
    [
        ({'settings': _settings(curation_paused=True)}, 'curation_paused'),
        ({'settings': _settings(automode_scope='all')}, 'invalid_scope'),
        ({'kind': 'delete'}, 'unknown_kind'),
        ({'scanner_allowed': False}, 'scanner_not_allowed'),
        ({'tools_changed': True}, 'tools_changed'),
        ({'source_count': 0}, 'no_sources'),
        ({'source_count': 6, 'max_sources': 5}, 'too_many_sources'),
        ({'max_sources': 0}, 'too_many_sources'),
        ({'base_matches': False}, 'base_conflict'),
        ({'applied_for_job': 1, 'max_applied_per_job': 1}, 'max_applied_per_job'),
        ({'applied_for_job': 0, 'max_applied_per_job': 0}, 'max_applied_per_job'),
    ],
)
async def test_deterministic_gates_block_before_classifier(
    overrides: dict[str, Any],
    expected_reason: str,
) -> None:
    """Пауза, scope, сканер, источники, база и лимит блокируют до модели."""
    case = _gate()

    decision = await case.gate.evaluate(_request(**overrides))

    assert decision.auto_mode == 'blocked'
    assert decision.auto_reason == expected_reason
    assert decision.risk_score is None
    assert case.guard.calls == []


@pytest.mark.parametrize('guard', [None, _Guard(active=False)])
async def test_missing_or_inactive_guard_fails_closed(guard: _Guard | None) -> None:
    """Отсутствующий или неактивный guard — error, не разрешение."""
    gate = SkillAutoModeGate(guard=guard, config=_config(), policy=_policy())

    decision = await gate.evaluate(_request())

    assert decision.auto_mode == 'error'
    assert decision.auto_reason == 'decision_model_unavailable'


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
async def test_classifier_failures_fail_closed(status: DecisionModelCallStatus) -> None:
    """Любой неуспешный исход классификатора — error без авто-применения."""
    guard = _Guard(
        result=DecisionModelCallResult(
            status=status,
            backend='typesafe',
            error_type='ProviderError',
            duration_ms=2.0,
        )
    )
    case = _gate(guard=guard)

    decision = await case.gate.evaluate(_request())

    assert decision.auto_mode == 'error'
    assert decision.auto_reason == f'decision_model_{status.value}'
    assert decision.risk_score is None


@pytest.mark.parametrize('probability', [None, math.nan, -0.1, 1.1, '0.9', True])
async def test_invalid_risk_answer_fails_closed(probability: object) -> None:
    """Отсутствующий, NaN, вне диапазона или нечисловой ответ — error."""
    case = _gate(guard=_Guard(result=_ok_result(probability)))

    decision = await case.gate.evaluate(_request())

    assert decision.auto_mode == 'error'
    assert decision.auto_reason == 'invalid_risk_answer'


async def test_classifier_exception_fails_closed() -> None:
    """Исключение guard превращается в error gate_failed."""
    case = _gate(guard=_Guard(error=RuntimeError('boom')))

    decision = await case.gate.evaluate(_request())

    assert decision.auto_mode == 'error'
    assert decision.auto_reason == 'gate_failed'


@pytest.mark.parametrize(
    ('probability', 'settings_overrides', 'config_overrides', 'expected_mode', 'expected_reason'),
    [
        (0.85, {}, {}, 'allowed', 'auto_approved'),
        (0.86, {}, {}, 'allowed', 'auto_approved'),
        (0.90, {}, {}, 'allowed', 'auto_approved'),
        (0.84, {}, {}, 'blocked', 'low_confidence'),
        (0.80, {'automode_min_confidence': 0.5}, {}, 'allowed', 'auto_approved'),
        (0.79, {'automode_min_confidence': 0.5}, {}, 'blocked', 'risk_too_high'),
        (0.80, {'automode_min_confidence': 0.5}, {'skill_automode_max_risk': 0.15}, 'blocked', 'risk_too_high'),
    ],
)
async def test_thresholds_combine_confidence_and_max_risk(
    probability: float,
    settings_overrides: dict[str, Any],
    config_overrides: dict[str, Any],
    expected_mode: str,
    expected_reason: str,
) -> None:
    """Разрешение требует вероятность >= min_confidence и риск <= max_risk."""
    case = _gate(
        config=_config(**config_overrides),
        guard=_Guard(result=_ok_result(probability)),
    )

    decision = await case.gate.evaluate(_request(settings=_settings(**settings_overrides)))

    assert decision.auto_mode == expected_mode
    assert decision.auto_reason == expected_reason
    assert decision.risk_score == pytest.approx(round(1.0 - probability, 6))


async def test_classifier_request_uses_job_id_as_run_id_and_no_payload_in_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Budget привязан к job_id; в лог идут только структурные поля без текста."""
    case = _gate(guard=_Guard(result=_ok_result(0.95, backend='typesafe')))
    request = _request()

    with caplog.at_level(logging.INFO, logger='src.infrastructure.decision_models.skill_automode'):
        decision = await case.gate.evaluate(request)

    assert decision.auto_mode == 'allowed'
    assert len(case.guard.calls) == 1
    classifier_request, run_id = case.guard.calls[0]
    assert run_id == str(request.job_id)
    assert classifier_request['state'] == _PROPOSAL_TEXT
    question = classifier_request['questions']['auto_apply_safe']
    assert getattr(question, 'type', None) == 'noul'
    assert question.instructions
    record = caplog.records[-1]
    assert record.__dict__['code'] == 'skill_automode_allowed'
    assert record.__dict__['backend'] == 'typesafe'
    assert record.__dict__['error_type'] is None
    assert isinstance(record.__dict__['duration_ms'], float)
    serialized = ' '.join(record.getMessage() + str(record.__dict__) for record in caplog.records)
    assert _PROPOSAL_TEXT not in serialized
