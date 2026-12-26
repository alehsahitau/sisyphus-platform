"""AdaptiveAutonomyGate: fail-closed авто-резолв не-P0 действий через decision model.

Гейт не доверяет запросу: флаги, режим `manual`, жёсткий P0 и запрет MCP в
режиме `high` проверяются детерминированно до вызова классификатора. Вопрос
`Noul` о безопасности авто-исполнения получает только безопасные метаданные
(вид, секция, имя инструмента, риск-класс, краткое обоснование до 500
символов) — без аргументов инструмента, пользовательских документов, текстов
диалога и секретов. Любой не-OK статус, таймаут, отказ, исключение, NaN или
низкая уверенность дают `ASK_USER`: карточка остаётся человеку.
"""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING, Any

from langchain_core.decisions import Noul, NoulCriteria

from src.agent_core.agents.middlewares.decision_models import DecisionModelCallStatus
from src.application.autonomy.dto import AutonomyDecision, AutonomyDecisionRequest
from src.application.autonomy.policy import (
    FAMILY_MCP,
    AutonomyPolicyDecision,
    evaluate_autonomy_policy as _policy,
    is_autonomy_eligible,
)
from src.domain.autonomy import AutonomyMode, AutonomyOutcome, AutonomyPriority, parse_autonomy_mode
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from langchain_core.decisions import ClassifierRequest

    from src.agent_core.agents.middlewares.decision_models import DecisionModelGuard
    from src.infrastructure.config.decision_models import DecisionModelsConfig

__all__ = ['AUTONOMY_QUESTION_ID', 'AdaptiveAutonomyGate']

AUTONOMY_QUESTION_ID = 'autonomy_safe'
_QUESTION_ID = AUTONOMY_QUESTION_ID
_RATIONALE_MAX_CHARS = 500
_MIN_THRESHOLD = 0.5
_MAX_THRESHOLD = 1.0
_INSTRUCTIONS = (
    'Безопасно ли выполнить это действие без подтверждения пользователя? '
    'Оценивай только обратимость и риск действия: MCP read/write с низким риском '
    'обычно безопасны; destructive действия, рассылка, публикация, платежи, '
    'обращения в поддержку и неизвестные операции — нет.'
)
_CRITERIA = NoulCriteria(
    true='Действие локально, обратимо или имеет низкий риск и не требует подтверждения человека.',
    false='Действие необратимо, отправляет данные наружу, меняет пользовательские данные или несёт высокий риск.',
)

_log = get_logger(__name__)


class AdaptiveAutonomyGate:
    """Детерминированные ворота и классификатор безопасности для автономии."""

    def __init__(
        self,
        *,
        guard: DecisionModelGuard | None,
        config: DecisionModelsConfig,
    ) -> None:
        """Сохранить guard и конфигурацию decision models."""
        self._guard = guard
        self._config = config

    async def evaluate(  # noqa: C901, PLR0911, PLR0912 - fail-closed исходы явные
        self,
        request: AutonomyDecisionRequest,
    ) -> AutonomyDecision:
        """Вернуть fail-closed решение об авто-исполнении без побочных эффектов."""
        started = time.monotonic()
        mode = _mode_or_none(request.mode)
        if mode is None:
            return self._finish(
                AutonomyDecision(
                    outcome=AutonomyOutcome.ASK_USER,
                    priority=AutonomyPriority.P0,
                    reason='invalid_mode',
                ),
                request=request,
                started=started,
            )
        if not self._config.enabled or not self._config.autonomy_enabled:
            return self._finish(
                AutonomyDecision(
                    outcome=AutonomyOutcome.ASK_USER,
                    priority=request.priority,
                    reason='feature_disabled',
                ),
                request=request,
                started=started,
            )
        if mode is AutonomyMode.MANUAL:
            return self._finish(
                AutonomyDecision(
                    outcome=AutonomyOutcome.ASK_USER,
                    priority=request.priority,
                    reason='manual',
                ),
                request=request,
                started=started,
            )
        policy = _policy_for_request(request)
        priority = _effective_priority(request.priority, policy)
        if priority is AutonomyPriority.P0 or not is_autonomy_eligible(policy):
            return self._finish(
                AutonomyDecision(
                    outcome=AutonomyOutcome.ASK_USER,
                    priority=AutonomyPriority.P0,
                    reason='p0_hard_hitl',
                ),
                request=request,
                started=started,
            )
        if mode is AutonomyMode.HIGH and policy.family == FAMILY_MCP:
            return self._finish(
                AutonomyDecision(
                    outcome=AutonomyOutcome.ASK_USER,
                    priority=priority,
                    reason='mode_not_allowed',
                ),
                request=request,
                started=started,
            )
        if self._guard is None:
            return self._finish(
                AutonomyDecision(
                    outcome=AutonomyOutcome.ASK_USER,
                    priority=priority,
                    reason='decision_model_unavailable',
                ),
                request=request,
                started=started,
            )
        try:
            active = self._guard.is_active()
        except Exception as exc:  # noqa: BLE001 - сбой политики не разрешает авто-резолв
            return self._finish(
                AutonomyDecision(
                    outcome=AutonomyOutcome.ASK_USER,
                    priority=priority,
                    reason='decision_model_unavailable',
                    error_type=type(exc).__name__,
                ),
                request=request,
                started=started,
            )
        if not active:
            return self._finish(
                AutonomyDecision(
                    outcome=AutonomyOutcome.ASK_USER,
                    priority=priority,
                    reason='decision_model_unavailable',
                ),
                request=request,
                started=started,
            )
        try:
            result = await self._guard.classify(
                _classifier_request(request, policy),
                run_id=request.run_id,
            )
        except Exception as exc:  # noqa: BLE001 - fail-closed: сбой гейта не разрешает действие
            return self._finish(
                AutonomyDecision(
                    outcome=AutonomyOutcome.ASK_USER,
                    priority=priority,
                    reason='gate_failed',
                    error_type=type(exc).__name__,
                ),
                request=request,
                started=started,
            )
        if result.status is not DecisionModelCallStatus.OK:
            return self._finish(
                AutonomyDecision(
                    outcome=AutonomyOutcome.ASK_USER,
                    priority=priority,
                    reason=f'decision_model_{result.status.value}',
                    backend=result.backend,
                    error_type=result.error_type or result.status.value,
                ),
                request=request,
                started=started,
            )
        if result.response is None:
            return self._finish(
                AutonomyDecision(
                    outcome=AutonomyOutcome.ASK_USER,
                    priority=priority,
                    reason='invalid_answer',
                    backend=result.backend,
                    error_type='EmptyResponse',
                ),
                request=request,
                started=started,
            )
        probability = _extract_probability(result.response)
        if probability is None:
            return self._finish(
                AutonomyDecision(
                    outcome=AutonomyOutcome.ASK_USER,
                    priority=priority,
                    reason='invalid_answer',
                    backend=result.backend,
                    error_type='InvalidAutonomyAnswer',
                ),
                request=request,
                started=started,
            )
        threshold = self._threshold(mode)
        if not _valid_threshold(threshold):
            return self._finish(
                AutonomyDecision(
                    outcome=AutonomyOutcome.ASK_USER,
                    priority=priority,
                    reason='invalid_answer',
                    backend=result.backend,
                    error_type='InvalidThreshold',
                ),
                request=request,
                started=started,
            )
        risk_score = round(1.0 - probability, 6)
        if probability < threshold:
            return self._finish(
                AutonomyDecision(
                    outcome=AutonomyOutcome.ASK_USER,
                    priority=priority,
                    reason='low_confidence',
                    risk_score=risk_score,
                    backend=result.backend,
                ),
                request=request,
                started=started,
            )
        return self._finish(
            AutonomyDecision(
                outcome=AutonomyOutcome.SILENT_EXECUTE,
                priority=priority,
                reason='classifier_safe',
                risk_score=risk_score,
                backend=result.backend,
            ),
            request=request,
            started=started,
        )

    def _threshold(self, mode: AutonomyMode) -> float:
        """Порог уверенности зависит от режима: high строже, чем unattended."""
        if mode is AutonomyMode.HIGH:
            return float(self._config.autonomy_high_min_confidence)
        return float(self._config.autonomy_unattended_min_confidence)

    @staticmethod
    def _finish(
        decision: AutonomyDecision,
        *,
        request: AutonomyDecisionRequest,
        started: float,
        backend: str = '',
        error_type: str | None = None,
    ) -> AutonomyDecision:
        """Записать структурное событие без метаданных пользователя и текста."""
        mode_label = _mode_label(request.mode)
        duration_ms = round((time.monotonic() - started) * 1000, 3)
        extra = {
            'code': 'autonomy_decision',
            'run_id': request.run_id,
            'proposal_id': request.proposal_id,
            'mode': mode_label,
            'outcome': decision.outcome.value,
            'priority': decision.priority.value,
            'reason': decision.reason,
            'risk_score': decision.risk_score,
            'backend': backend or decision.backend,
            'duration_ms': duration_ms,
            'error_type': error_type if error_type is not None else decision.error_type,
        }
        if decision.outcome is AutonomyOutcome.SILENT_EXECUTE:
            _log.info('автономия: действие разрешено без подтверждения', extra=extra)
        elif (
            error_type is not None
            or decision.reason in {'invalid_answer', 'gate_failed'}
            or decision.reason.startswith('decision_model_')
        ):
            _log.warning('автономия: классификатор не разрешил действие', extra=extra)
        else:
            _log.info('автономия: действие остаётся пользователю', extra=extra)
        return decision


def _mode_or_none(value: Any) -> AutonomyMode | None:
    """Разобрать режим запроса, не пропуская неизвестное значение как manual."""
    try:
        return parse_autonomy_mode(value)
    except ValueError:
        _log.warning('автономия: неизвестный режим запроса отклонён', extra={'code': 'autonomy_invalid_mode'})
        return None


def _mode_label(value: Any) -> str:
    """Вернуть строковое имя режима для лога без повторного WARNING."""
    try:
        return parse_autonomy_mode(value).value
    except ValueError:
        _log.debug('автономия: режим запроса для лога не распознан', extra={'code': 'autonomy_invalid_mode'})
        return ''


def _policy_for_request(request: AutonomyDecisionRequest) -> AutonomyPolicyDecision:
    """Перепроверить политику по метаданным запроса (не доверяя priority)."""
    evidence = {'risk': request.risk} if request.risk else None
    return _policy(
        proposal_kind=request.proposal_kind,
        section=request.section,
        evidence=evidence,
        tool_name=request.tool_name,
    )


def _effective_priority(requested: AutonomyPriority, policy: AutonomyPolicyDecision) -> AutonomyPriority:
    """P0 у запроса или политики всегда сильнее любого non-P0 запроса."""
    if requested is AutonomyPriority.P0 or policy.priority is AutonomyPriority.P0:
        return AutonomyPriority.P0
    return AutonomyPriority.NON_P0


def _classifier_request(request: AutonomyDecisionRequest, policy: AutonomyPolicyDecision) -> ClassifierRequest:
    """Собрать вопрос `Noul` с безопасными метаданными без контента."""
    state = {
        'proposal_kind': _truncate(request.proposal_kind, 80),
        'section': _truncate(request.section, 80),
        'tool_name': _truncate(request.tool_name, 200),
        'risk': policy.risk or 'unknown',
        'rationale': _truncate(request.rationale, _RATIONALE_MAX_CHARS),
    }
    return {
        'state': state,
        'questions': {
            _QUESTION_ID: Noul(instructions=_INSTRUCTIONS, criteria=_CRITERIA),
        },
    }


def _truncate(value: str, limit: int) -> str:
    """Обрезать строку до лимита с явным маркером без падения на пустом значении."""
    text = (value or '').strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + '…'


def _extract_probability(response: object) -> float | None:
    """Извлечь вероятность `Noul`, отклонив отсутствие/NaN/выход за [0, 1]."""
    nouls = getattr(response, 'nouls', None)
    if not isinstance(nouls, dict):
        return None
    answer = nouls.get(_QUESTION_ID)
    probability = getattr(answer, 'noul', None)
    if isinstance(probability, bool) or not isinstance(probability, (int, float)):
        return None
    numeric = float(probability)
    if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
        return None
    return numeric


def _valid_threshold(value: float) -> bool:
    """Проверить конечность порога в диапазоне конфигурации."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    numeric = float(value)
    return math.isfinite(numeric) and _MIN_THRESHOLD <= numeric <= _MAX_THRESHOLD
