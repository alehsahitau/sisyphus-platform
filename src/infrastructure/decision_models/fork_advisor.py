"""ForkAdvisor: совет по ветвлению после завершённого обычного хода.

Классификатор получает только два обрезанных текста — последний пользовательский
запрос и финальный ответ ассистента, без истории, результатов инструментов
и секретов. Любой не-OK статус, сбой, невалидный/неизвестный ответ или низкая
уверенность дают `NO_FORK`: фича не создаёт побочных эффектов. Логи содержат
только структурные поля без текста.
"""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING, Any

from langchain_core.decisions import Choice

from src.agent_core.agents.middlewares.decision_models import DecisionModelCallStatus
from src.domain.speculative_fork import (
    FORK_ADVISOR_ANSWER_MAX_CHARS,
    FORK_ADVISOR_MIN_ANSWER_CHARS,
    FORK_ADVISOR_REQUEST_MAX_CHARS,
    ForkAdvice,
    ForkAdviceDecision,
    downgrade_fork_advice,
    fork_truncate,
)
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from langchain_core.decisions import ClassifierRequest, ClassifierResponse

    from src.agent_core.agents.middlewares.decision_models import DecisionModelGuard
    from src.infrastructure.config.decision_models import DecisionModelsConfig

__all__ = [
    'FORK_ADVISOR_QUESTION_ID',
    'NO_FORK_LABEL',
    'PROPOSE_FORK_LABEL',
    'SPECULATIVE_AUTO_FORK_LABEL',
    'ForkAdvisor',
]

FORK_ADVISOR_QUESTION_ID = 'fork_advice'
NO_FORK_LABEL = ForkAdvice.NO_FORK.value
PROPOSE_FORK_LABEL = ForkAdvice.PROPOSE_FORK.value
SPECULATIVE_AUTO_FORK_LABEL = ForkAdvice.SPECULATIVE_AUTO_FORK.value
_MIN_THRESHOLD = 0.5
_MAX_THRESHOLD = 1.0
_LABELS = frozenset({NO_FORK_LABEL, PROPOSE_FORK_LABEL, SPECULATIVE_AUTO_FORK_LABEL})

_INSTRUCTIONS = (
    'Ответ ассистента завершён. Реши, стоит ли предложить пользователю ветвление '
    'диалога: один достаточный ответ (no_fork), явная развилка направлений '
    '(propose_fork) или неоднозначный запрос с несколькими существенно разными '
    'хорошими подходами (speculative_auto_fork).'
)
_CRITERIA: dict[str, Any] = {
    NO_FORK_LABEL: (
        'Ответ достаточный и однозначный: ветвить нечего, дополнительные направления '
        'не дадут пользователю существенно другого результата.'
    ),
    PROPOSE_FORK_LABEL: (
        'В ответе есть развилка или альтернативные направления, и полезно предложить '
        'пользователю ответвить диалог, но без автоматического запуска веток.'
    ),
    SPECULATIVE_AUTO_FORK_LABEL: (
        'Ответ неоднозначен или есть несколько существенно разных хороших подходов; '
        'полезно заранее получить две альтернативы и сравнить их.'
    ),
}

_log = get_logger(__name__)


class ForkAdvisor:
    """Советник ветвления поверх guard'а decision models с fail-open `NO_FORK`."""

    def __init__(
        self,
        *,
        guard: DecisionModelGuard | None,
        config: DecisionModelsConfig,
    ) -> None:
        """Сохранить guard и конфигурацию порогов."""
        self._guard = guard
        self._config = config

    async def advise(  # noqa: C901, PLR0911 - явные fail-open исходы
        self,
        *,
        run_id: str,
        user_request: str,
        final_answer: str,
    ) -> ForkAdviceDecision:
        """Оценить завершённый ответ и вернуть безопасный совет по ветвлению."""
        request_text = (user_request or '').strip()
        answer_text = (final_answer or '').strip()
        if not self._config.enabled or not self._config.fork_advisor_enabled:
            return ForkAdviceDecision(advice=ForkAdvice.NO_FORK, fallback=False, reason='disabled')
        if not request_text or len(answer_text) < FORK_ADVISOR_MIN_ANSWER_CHARS:
            return ForkAdviceDecision(
                advice=ForkAdvice.NO_FORK,
                fallback=False,
                reason='insufficient_context',
            )
        started = time.monotonic()
        if self._guard is None:
            return self._fallback(
                run_id=run_id,
                status='unavailable',
                error_type='GuardMissing',
                started=started,
                reason='decision_model_unavailable',
            )
        try:
            active = self._guard.is_active()
        except Exception as exc:  # noqa: BLE001 - сбой политики не разрешает ветвление
            return self._fallback(
                run_id=run_id,
                status='unavailable',
                error_type=type(exc).__name__,
                started=started,
                reason='decision_model_unavailable',
            )
        if not active:
            return self._fallback(
                run_id=run_id,
                status='inactive',
                error_type='GuardInactive',
                started=started,
                reason='decision_model_unavailable',
            )
        request: ClassifierRequest = {
            'state': {
                'user_request': fork_truncate(request_text, FORK_ADVISOR_REQUEST_MAX_CHARS),
                'final_answer': fork_truncate(answer_text, FORK_ADVISOR_ANSWER_MAX_CHARS),
            },
            'questions': {
                FORK_ADVISOR_QUESTION_ID: Choice(instructions=_INSTRUCTIONS, criteria=_CRITERIA),
            },
        }
        try:
            result = await self._guard.classify(request, run_id=run_id)
        except Exception as exc:  # noqa: BLE001 - fail-open: сбой не создаёт побочных эффектов
            return self._fallback(
                run_id=run_id,
                status='exception',
                error_type=type(exc).__name__,
                started=started,
                reason='classifier_exception',
            )
        status = getattr(result, 'status', None)
        if status is not DecisionModelCallStatus.OK:
            status_value = getattr(status, 'value', str(status or 'unknown'))
            return self._fallback(
                run_id=run_id,
                status=str(status_value),
                backend=str(getattr(result, 'backend', '') or ''),
                error_type=getattr(result, 'error_type', None) or str(status_value),
                started=started,
                reason='decision_model_unavailable',
            )
        response = getattr(result, 'response', None)
        backend = str(getattr(result, 'backend', '') or '')
        extracted = _extract_choice(response)
        if extracted is None:
            return self._fallback(
                run_id=run_id,
                status='invalid_answer',
                backend=backend,
                error_type='InvalidChoiceAnswer',
                started=started,
            )
        choice, confidence = extracted
        if choice not in _LABELS:
            return self._fallback(
                run_id=run_id,
                status='unknown_choice',
                backend=backend,
                error_type='UnknownChoice',
                confidence=confidence,
                started=started,
            )
        threshold = float(self._config.fork_advisor_min_confidence)
        if not math.isfinite(threshold) or not _MIN_THRESHOLD <= threshold <= _MAX_THRESHOLD:
            return self._fallback(
                run_id=run_id,
                status='invalid_threshold',
                backend=backend,
                error_type='InvalidThreshold',
                confidence=confidence,
                started=started,
            )
        raw_advice = ForkAdvice(choice)
        if raw_advice is not ForkAdvice.NO_FORK and confidence < threshold:
            return self._fallback(
                run_id=run_id,
                status='low_confidence',
                backend=backend,
                error_type=None,
                confidence=confidence,
                started=started,
            )
        advice = downgrade_fork_advice(
            raw_advice,
            fork_advisor_enabled=self._config.fork_advisor_enabled,
            speculative_fork_enabled=self._config.speculative_fork_enabled,
        )
        duration_ms = round((time.monotonic() - started) * 1000, 3)
        reason = 'decision'
        if raw_advice is ForkAdvice.SPECULATIVE_AUTO_FORK and advice is ForkAdvice.PROPOSE_FORK:
            reason = 'speculative_disabled'
        decision = ForkAdviceDecision(
            advice=advice,
            confidence=confidence,
            fallback=False,
            reason=reason,
            backend=backend,
            duration_ms=duration_ms,
        )
        _log.info(
            'fork advisor: совет по ветвлению',
            extra={
                'code': 'fork_advisor_decision',
                'run_id': run_id,
                'outcome': advice.value,
                'confidence': confidence,
                'backend': backend,
                'duration_ms': duration_ms,
                'reason': reason,
            },
        )
        return decision

    def _fallback(
        self,
        *,
        run_id: str,
        status: str,
        started: float,
        backend: str = '',
        error_type: str | None = None,
        confidence: float | None = None,
        reason: str | None = None,
    ) -> ForkAdviceDecision:
        """Вернуть `NO_FORK` и записать структурный WARNING без текста."""
        duration_ms = round((time.monotonic() - started) * 1000, 3)
        _log.warning(
            'fork advisor: ветвление не предложено',
            extra={
                'code': 'fork_advisor_fallback',
                'run_id': run_id,
                'status': status,
                'outcome': ForkAdvice.NO_FORK.value,
                'confidence': confidence,
                'backend': backend,
                'duration_ms': duration_ms,
                'error_type': error_type,
            },
        )
        return ForkAdviceDecision(
            advice=ForkAdvice.NO_FORK,
            confidence=confidence,
            fallback=True,
            reason=reason or status,
            backend=backend,
            duration_ms=duration_ms,
            error_type=error_type,
        )


def _extract_choice(response: ClassifierResponse | Any) -> tuple[str, float] | None:  # noqa: PLR0911 - явные проверки
    """Извлечь метку и конечную уверенность из ответа `Choice`, иначе `None`."""
    if response is None:
        return None
    choices = getattr(response, 'choices', None)
    if not isinstance(choices, dict):
        return None
    answer = choices.get(FORK_ADVISOR_QUESTION_ID)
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
