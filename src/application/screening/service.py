"""Сценарий screening: один вероятностный ответ превращается в решение.

Воздержание — честный исход: таймаут, сбой адаптера и нарушение контракта
ответа не притворяются «пропустить». Порог применяется только в `enforce`;
в `shadow` решение всё равно считается и пишется в наблюдаемость, но действие
остаётся `PASS`. Отмена запуска не перехватывается.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Final

from src.application.screening.contracts import (
    AbstainReason,
    BinaryQuestion,
    ScreeningAction,
    ScreeningContractError,
    ScreeningDecision,
    ScreeningEvent,
    ScreeningPolicy,
    ScreeningTaskPolicy,
    validate_result,
)

if TYPE_CHECKING:
    from src.application.screening.contracts import DecisionRequest, DecisionResult
    from src.application.screening.ports import ScreeningModelPort, ScreeningObserverPort

__all__ = [
    'EVENT_DECISION',
    'EVENT_INVALID_RESPONSE',
    'EVENT_TIMEOUT',
    'EVENT_UNAVAILABLE',
    'ScreeningService',
]

_log = logging.getLogger(__name__)

EVENT_DECISION: Final[str] = 'screening_decision'
EVENT_TIMEOUT: Final[str] = 'screening_timeout'
EVENT_UNAVAILABLE: Final[str] = 'screening_unavailable'
EVENT_INVALID_RESPONSE: Final[str] = 'screening_invalid_response'


class ScreeningService:
    """Оценить вызов и вернуть действие с причиной воздержания."""

    def __init__(self, *, deadline_s: float, max_questions: int, max_context_chars: int) -> None:
        """Собрать сервис с пределами, приходящими из `ScreeningConfig`.

        Args:
            deadline_s: Дедлайн одного вызова модели.
            max_questions: Предел числа вопросов в запросе.
            max_context_chars: Предел длины сериализованного контекста.

        Raises:
            ValueError: Любой предел не положителен.
        """
        if deadline_s <= 0 or max_questions <= 0 or max_context_chars <= 0:
            raise ValueError('пределы screening-сервиса должны быть положительными')
        self._deadline_s = deadline_s
        self._max_questions = max_questions
        self._max_context_chars = max_context_chars

    async def screen(
        self,
        request: DecisionRequest,
        *,
        policy: ScreeningPolicy,
        task_policy: ScreeningTaskPolicy,
        model: ScreeningModelPort,
        observer: ScreeningObserverPort,
    ) -> ScreeningDecision:
        """Вернуть решение по вызову; отмена пробрасывается как есть.

        Raises:
            ValueError: Политика задачи относится к другой задаче.
        """
        if task_policy.task_id != request.task_id:
            raise ValueError('политика задачи не совпадает с запросом')

        try:
            async with asyncio.timeout(self._deadline_s):
                result = await model.evaluate(request, deadline_s=self._deadline_s)
        except TimeoutError:
            return self._abstain(
                request,
                policy,
                AbstainReason.TIMEOUT,
                observer,
                code=EVENT_TIMEOUT,
                error_type=None,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - сбой адаптера превращается в воздержание
            return self._abstain(
                request,
                policy,
                AbstainReason.UNAVAILABLE,
                observer,
                code=EVENT_UNAVAILABLE,
                error_type=type(exc).__name__,
            )

        try:
            validate_result(
                result,
                request=request,
                max_questions=self._max_questions,
                max_context_chars=self._max_context_chars,
            )
        except ScreeningContractError as exc:
            return self._abstain(
                request,
                policy,
                exc.reason,
                observer,
                code=EVENT_INVALID_RESPONSE,
                error_type=type(exc).__name__,
            )

        accept = _accept_probability(request, result)
        would_block = accept is not None and accept < task_policy.accept_threshold
        action = ScreeningAction.BLOCK if policy.mode == 'enforce' and would_block else ScreeningAction.PASS
        decision = ScreeningDecision(
            action=action,
            would_block=would_block,
            task_id=request.task_id,
            policy_version=policy.policy_version,
            accept_probability=accept,
        )
        self._record(
            observer,
            ScreeningEvent(
                code=EVENT_DECISION,
                task_id=request.task_id,
                action=action,
                would_block=would_block,
            ),
        )
        return decision

    def _abstain(
        self,
        request: DecisionRequest,
        policy: ScreeningPolicy,
        reason: AbstainReason,
        observer: ScreeningObserverPort,
        *,
        code: str,
        error_type: str | None,
    ) -> ScreeningDecision:
        """Собрать решение-воздержание и записать его событие."""
        decision = ScreeningDecision(
            action=ScreeningAction.ABSTAIN,
            would_block=False,
            task_id=request.task_id,
            policy_version=policy.policy_version,
            abstain_reason=reason,
        )
        self._record(
            observer,
            ScreeningEvent(
                code=code,
                task_id=request.task_id,
                action=ScreeningAction.ABSTAIN,
                would_block=False,
                reason=reason,
                error_type=error_type,
            ),
        )
        return decision

    def _record(self, observer: ScreeningObserverPort, event: ScreeningEvent) -> None:
        """Записать событие; сбой наблюдаемости не меняет решение."""
        try:
            observer.record(event)
        except Exception as exc:  # noqa: BLE001 - телеметрия не должна ронять сценарий
            _log.warning(
                'screening: событие не записано', extra={'event': event.code, 'error_type': type(exc).__name__}
            )


def _accept_probability(request: DecisionRequest, result: DecisionResult) -> float | None:
    """Вернуть минимальную вероятность `accept` по бинарным вопросам.

    Несколько бинарных вопросов трактуются консервативно: блокирует худший
    ответ, иначе один «пропускающий» вопрос маскировал бы остальные.
    """
    binary_ids = {question.id for question in request.questions if isinstance(question, BinaryQuestion)}
    if not binary_ids:
        return None
    values = [answer.probabilities['accept'] for answer in result.answers if answer.question_id in binary_ids]
    return min(values) if values else None
