"""SmartSteerTriage: вопрос классификатору о ветке вместо дополнения к запуску.

Классификатор получает только два пользовательских текста — запрос активного
запуска и новое сообщение — и один вопрос `Choice` с метками `additive_hint`
и `side_branch`. Любой сбой, выключенный/убитый слой, таймаут, отказ,
исчерпанный бюджет, пустой или невалидный ответ и уверенность ниже порога
дают `ADDITIVE_HINT`: сообщение уходит в обычную очередь, как раньше.
`SIDE_BRANCH` — только явное уверенное решение, и оно никогда не запускает
ветку само: приложение показывает карточку предложения пользователю.

Логи содержат только структурные поля без текста сообщений и секретов.
"""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING, Any

from langchain_core.decisions import Choice

from src.agent_core.agents.middlewares.decision_models import DecisionModelCallStatus
from src.domain.steer_triage import (
    STEER_ACTIVE_PROMPT_MAX_CHARS,
    STEER_MESSAGE_MAX_CHARS,
    SteerTriageClassification,
    SteerTriageOutcome,
    truncate_for_classifier,
)
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from langchain_core.decisions import ClassifierRequest, ClassifierResponse

    from src.agent_core.agents.middlewares.decision_models import DecisionModelGuard
    from src.infrastructure.config.decision_models import DecisionModelsConfig

__all__ = [
    'ADDITIVE_HINT_LABEL',
    'SIDE_BRANCH_LABEL',
    'STEER_TRIAGE_QUESTION_ID',
    'SmartSteerTriageClassifier',
]

STEER_TRIAGE_QUESTION_ID = 'steer_triage'
ADDITIVE_HINT_LABEL = 'additive_hint'
SIDE_BRANCH_LABEL = 'side_branch'
_QUESTION_ID = STEER_TRIAGE_QUESTION_ID
_ADDITIVE_HINT_LABEL = ADDITIVE_HINT_LABEL
_SIDE_BRANCH_LABEL = SIDE_BRANCH_LABEL
_LABELS = frozenset({_ADDITIVE_HINT_LABEL, _SIDE_BRANCH_LABEL})

_INSTRUCTIONS = (
    'Пользователь написал сообщение во время выполнения текущего запуска ассистента. '
    'Реши, относится ли новое сообщение к текущей задаче (уточнение, дополнение, '
    'подсказка, ограничение, исправление или продолжение) или это отдельная тема, '
    'которую логичнее вести в отдельной ветке.'
)
_CRITERIA: dict[str, Any] = {
    _ADDITIVE_HINT_LABEL: (
        'Уточнение, дополнение, подсказка, ограничение или исправление к текущей задаче '
        'запуска; сообщение помогает продолжить текущий ответ.'
    ),
    _SIDE_BRANCH_LABEL: (
        'Независимая новая тема или задача, смена направления или отдельный запрос, '
        'который не относится к текущей задаче и логичнее вести отдельным разговором.'
    ),
}

_log = get_logger(__name__)


class SmartSteerTriageClassifier:
    """Классификатор триажа поверх guard'а decision models с fallback в очередь."""

    def __init__(
        self,
        *,
        guard: DecisionModelGuard | None,
        config: DecisionModelsConfig,
    ) -> None:
        """Сохранить guard и конфигурацию порогов."""
        self._guard = guard
        self._config = config

    async def classify(  # noqa: PLR0911 - явные fallback-исходы без исключений наружу
        self,
        *,
        run_id: str,
        active_prompt: str,
        message: str,
    ) -> SteerTriageClassification:
        """Оценить сообщение активного запуска и вернуть безопасное решение."""
        started = time.monotonic()
        if not self._config.enabled or not self._config.steer_triage_enabled:
            return self._finish(self._fallback('disabled'), run_id=run_id, started=started)
        if self._guard is None or not self._guard.is_active():
            return self._finish(self._fallback('decision_model_unavailable'), run_id=run_id, started=started)
        request: ClassifierRequest = {
            'state': {
                'active_prompt': truncate_for_classifier(active_prompt, STEER_ACTIVE_PROMPT_MAX_CHARS),
                'message': truncate_for_classifier(message, STEER_MESSAGE_MAX_CHARS),
            },
            'questions': {
                _QUESTION_ID: Choice(instructions=_INSTRUCTIONS, criteria=_CRITERIA),
            },
        }
        try:
            result = await self._guard.classify(request, run_id=run_id)
        except Exception as exc:  # noqa: BLE001 - fallback в очередь: сбой не теряет сообщение
            return self._finish(
                self._fallback('classifier_exception', error_type=type(exc).__name__),
                run_id=run_id,
                started=started,
            )
        if result.status is not DecisionModelCallStatus.OK:
            return self._finish(
                self._fallback(
                    f'decision_model_{result.status.value}',
                    backend=result.backend,
                    error_type=result.error_type or result.status.value,
                ),
                run_id=run_id,
                started=started,
            )
        if result.response is None:
            return self._finish(
                self._fallback('invalid_answer', backend=result.backend, error_type='EmptyResponse'),
                run_id=run_id,
                started=started,
            )
        answer = _extract_choice(result.response)
        if answer is None:
            return self._finish(
                self._fallback(
                    'invalid_answer',
                    backend=result.backend,
                    error_type='InvalidChoiceAnswer',
                ),
                run_id=run_id,
                started=started,
            )
        choice, confidence = answer
        if choice not in _LABELS:
            return self._finish(
                self._fallback('unknown_choice', backend=result.backend, confidence=confidence),
                run_id=run_id,
                started=started,
            )
        if choice == _SIDE_BRANCH_LABEL:
            if confidence >= self._config.steer_triage_side_branch_min_confidence:
                decision = SteerTriageClassification(
                    outcome=SteerTriageOutcome.SIDE_BRANCH,
                    confidence=confidence,
                    fallback=False,
                    reason='side_branch',
                    backend=result.backend,
                )
                return self._finish(decision, run_id=run_id, started=started)
            decision = SteerTriageClassification(
                outcome=SteerTriageOutcome.ADDITIVE_HINT,
                confidence=confidence,
                fallback=True,
                reason='low_confidence',
                backend=result.backend,
            )
            return self._finish(decision, run_id=run_id, started=started)
        return self._finish(
            SteerTriageClassification(
                outcome=SteerTriageOutcome.ADDITIVE_HINT,
                confidence=confidence,
                fallback=False,
                reason='additive_hint',
                backend=result.backend,
            ),
            run_id=run_id,
            started=started,
        )

    @staticmethod
    def _fallback(
        reason: str,
        *,
        backend: str = '',
        error_type: str | None = None,
        confidence: float | None = None,
    ) -> SteerTriageClassification:
        """Собрать безопасное additive-решение при отсутствии уверенного ответа."""
        return SteerTriageClassification(
            outcome=SteerTriageOutcome.ADDITIVE_HINT,
            confidence=confidence,
            fallback=True,
            reason=reason,
            backend=backend,
            error_type=error_type,
        )

    @staticmethod
    def _finish(
        decision: SteerTriageClassification,
        *,
        run_id: str,
        started: float,
    ) -> SteerTriageClassification:
        """Записать структурное событие без текста и вернуть решение."""
        duration_ms = round((time.monotonic() - started) * 1000, 3)
        extra = {
            'code': f'steer_triage_{decision.outcome.value}',
            'run_id': run_id,
            'outcome': decision.outcome.value,
            'confidence': decision.confidence,
            'fallback': decision.fallback,
            'reason': decision.reason,
            'backend': decision.backend,
            'duration_ms': duration_ms,
            'error_type': decision.error_type,
        }
        if decision.outcome is SteerTriageOutcome.SIDE_BRANCH:
            _log.info('триаж запуска: предложена отдельная ветка', extra=extra)
        elif decision.fallback and decision.reason in {'low_confidence', 'disabled'}:
            _log.info('триаж запуска: сообщение остаётся в текущем запуске', extra=extra)
        elif decision.fallback:
            _log.warning('триаж запуска: классификатор недоступен, сообщение в очередь', extra=extra)
        else:
            _log.debug('триаж запуска: сообщение дополняет текущую задачу', extra=extra)
        return SteerTriageClassification(
            outcome=decision.outcome,
            confidence=decision.confidence,
            fallback=decision.fallback,
            reason=decision.reason,
            backend=decision.backend,
            duration_ms=duration_ms,
            error_type=decision.error_type,
        )


def _extract_choice(response: ClassifierResponse) -> tuple[str, float] | None:
    """Извлечь метку и конечную уверенность из ответа `Choice`, иначе `None`."""
    choices = getattr(response, 'choices', None)
    if not isinstance(choices, dict):
        return None
    answer = choices.get(_QUESTION_ID)
    if answer is None:
        return None
    choice = getattr(answer, 'choice', None)
    confidence = getattr(answer, 'confidence', None)
    if not isinstance(choice, str):
        return None
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        return None
    numeric = float(confidence)
    if not math.isfinite(numeric) or numeric < 0.0 or numeric > 1.0:
        return None
    return choice, numeric
