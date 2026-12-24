"""Рантайм decision models: политика, бюджет, таймаут и наблюдаемость.

Каждый вызов классификатора проходит через один guard: проверка enabled/killed
на каждом шаге, bounded-бюджет по `run_id`, таймаут через `asyncio.timeout` и
структурированный исход без payload. Сбой провайдера не бросается исключением
наружу: middleware решают, применять fail-open (router) или fail-closed
(auto mode).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from langchain_core.exceptions import ModelRefusalError, ModelTimeoutError

from src.agent_core.agents.middlewares.decision_models import (
    DecisionModelCallResult,
    DecisionModelCallStatus,
    DecisionModelGuard,
)
from src.infrastructure.decision_models.circuit import (
    DecisionModelBudget,
    DecisionModelRuntimePolicy,
    DecisionModelRuntimeSnapshot,
)
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from langchain_core.decisions import BaseDecisionModel, ClassifierRequest

__all__ = [
    'DecisionModelCallResult',
    'DecisionModelCallStatus',
    'DecisionModelGuard',
    'DecisionModelRuntime',
    'resolve_run_id',
]

_log = get_logger(__name__)


class DecisionModelRuntime:
    """Guard вызовов decision model с политикой, бюджетом и таймаутом."""

    __slots__ = ('_budget', '_classifier', '_policy')

    def __init__(
        self,
        classifier: BaseDecisionModel,
        policy: DecisionModelRuntimePolicy,
        budget: DecisionModelBudget | None = None,
    ) -> None:
        """Собрать рантайм поверх готового классификатора и политики."""
        self._classifier = classifier
        self._policy = policy
        self._budget = budget if budget is not None else DecisionModelBudget()

    @property
    def policy(self) -> DecisionModelRuntimePolicy:
        """Политика с kill switch и пределами вызова."""
        return self._policy

    @property
    def budget(self) -> DecisionModelBudget:
        """Хранилище бюджета вызовов по запускам."""
        return self._budget

    def is_active(self) -> bool:
        """Разрешены ли вызовы классификатора текущей политикой."""
        return self._policy.snapshot().active

    async def classify(
        self,
        request: ClassifierRequest,
        *,
        run_id: str | None = None,
    ) -> DecisionModelCallResult:
        """Выполнить вызов классификатора и вернуть структурный исход."""
        started = time.monotonic()
        resolved_run_id = resolve_run_id(run_id)
        snapshot = self._policy.snapshot()
        gate = self._gate(snapshot, resolved_run_id, started)
        if gate is not None:
            return gate

        try:
            async with asyncio.timeout(snapshot.timeout_s):
                response = await self._classifier.ainvoke(request)
        except (TimeoutError, ModelTimeoutError) as exc:
            _log.warning(
                'decision models: таймаут вызова классификатора',
                extra=self._event_extra(
                    'decision_model_timeout', snapshot.backend, resolved_run_id, started, type(exc).__name__
                ),
            )
            return self._failure_result(
                DecisionModelCallStatus.TIMEOUT,
                snapshot.backend,
                resolved_run_id,
                started,
                exc,
            )
        except ModelRefusalError as exc:
            _log.warning(
                'decision models: классификатор отказал в ответе',
                extra=self._event_extra(
                    'decision_model_refused', snapshot.backend, resolved_run_id, started, type(exc).__name__
                ),
            )
            return self._failure_result(
                DecisionModelCallStatus.REFUSED,
                snapshot.backend,
                resolved_run_id,
                started,
                exc,
            )
        except asyncio.CancelledError as exc:
            _log.debug(
                'decision models: вызов классификатора отменён',
                extra=self._event_extra(
                    'decision_model_cancelled', snapshot.backend, resolved_run_id, started, type(exc).__name__
                ),
            )
            raise
        except Exception as exc:  # noqa: BLE001 - сбой провайдера конвертируется в структурный отказ
            _log.error(
                'decision models: классификатор недоступен',
                extra=self._event_extra(
                    'decision_model_unavailable', snapshot.backend, resolved_run_id, started, type(exc).__name__
                ),
            )
            return self._failure_result(
                DecisionModelCallStatus.ERROR,
                snapshot.backend,
                resolved_run_id,
                started,
                exc,
            )
        return self._finalize(response, resolved_run_id, started)

    def _gate(
        self,
        snapshot: DecisionModelRuntimeSnapshot,
        run_id: str | None,
        started: float,
    ) -> DecisionModelCallResult | None:
        """Проверить политику и зарезервировать бюджет до вызова классификатора."""
        if snapshot.killed:
            return self._skipped(DecisionModelCallStatus.KILLED, snapshot, run_id, started)
        if not snapshot.enabled:
            return self._skipped(DecisionModelCallStatus.DISABLED, snapshot, run_id, started)
        if self._budget.reserve(run_id, snapshot.max_calls_per_run):
            return None
        if self._budget.mark_warned(run_id):
            self._log_event(
                'warning',
                code='decision_model_budget_exhausted',
                message='decision models: бюджет вызовов запуска исчерпан',
                snapshot_backend=snapshot.backend,
                run_id=run_id,
                duration_ms=_elapsed_ms(started),
                error_type='BudgetExhausted',
            )
        return DecisionModelCallResult(
            status=DecisionModelCallStatus.BUDGET_EXHAUSTED,
            backend=snapshot.backend,
            run_id=run_id,
            duration_ms=_elapsed_ms(started),
            error_type='BudgetExhausted',
        )

    def _finalize(
        self,
        response: Any,
        run_id: str | None,
        started: float,
    ) -> DecisionModelCallResult:
        """Проверить поздний kill и вернуть успешный результат."""
        after = self._policy.snapshot()
        if after.killed:
            return self._skipped(DecisionModelCallStatus.KILLED, after, run_id, started)
        if not after.enabled:
            return self._skipped(DecisionModelCallStatus.DISABLED, after, run_id, started)
        duration_ms = _elapsed_ms(started)
        self._log_event(
            'debug',
            code='decision_model_call',
            message='decision models: классификатор ответил',
            snapshot_backend=after.backend,
            run_id=run_id,
            duration_ms=duration_ms,
            error_type=None,
        )
        return DecisionModelCallResult(
            status=DecisionModelCallStatus.OK,
            response=response,
            backend=after.backend,
            run_id=run_id,
            duration_ms=duration_ms,
        )

    def _failure_result(
        self,
        status: DecisionModelCallStatus,
        backend: str,
        run_id: str | None,
        started: float,
        exc: BaseException,
    ) -> DecisionModelCallResult:
        """Собрать структурный результат сбоя без payload."""
        return DecisionModelCallResult(
            status=status,
            backend=backend,
            run_id=run_id,
            duration_ms=_elapsed_ms(started),
            error_type=type(exc).__name__,
        )

    @staticmethod
    def _skipped(
        status: DecisionModelCallStatus,
        snapshot: DecisionModelRuntimeSnapshot,
        run_id: str | None,
        started: float,
    ) -> DecisionModelCallResult:
        """Вернуть результат пропуска без вызова классификатора."""
        return DecisionModelCallResult(
            status=status,
            backend=snapshot.backend,
            run_id=run_id,
            duration_ms=_elapsed_ms(started),
        )

    @staticmethod
    def _event_extra(
        code: str,
        backend: str,
        run_id: str | None,
        started: float,
        error_type: str | None,
    ) -> dict[str, object]:
        """Собрать разрешённые структурные поля события без payload."""
        return {
            'code': code,
            'backend': backend,
            'run_id': run_id,
            'duration_ms': _elapsed_ms(started),
            'error_type': error_type,
        }

    @staticmethod
    def _log_event(
        level: str,
        *,
        code: str,
        message: str,
        snapshot_backend: str,
        run_id: str | None,
        duration_ms: float | None,
        error_type: str | None,
    ) -> None:
        """Записать событие слоя только со структурными полями."""
        extra = {
            'code': code,
            'backend': snapshot_backend,
            'run_id': run_id,
            'duration_ms': duration_ms,
            'error_type': error_type,
        }
        if level == 'error':
            _log.error(message, extra=extra)
        elif level == 'warning':
            _log.warning(message, extra=extra)
        else:
            _log.debug(message, extra=extra)


def resolve_run_id(explicit: str | None = None) -> str | None:
    """Вернуть `run_id` из аргумента или `configurable` текущего графа."""
    if explicit is not None:
        value = explicit.strip()
        if value:
            return value
    try:
        from langgraph.config import get_config  # noqa: PLC0415 - вне графа конфигурации нет

        config = get_config()
    except Exception:  # noqa: BLE001 - прямой вызов вне графа допустим
        return None
    configurable = config.get('configurable') if isinstance(config, Mapping) else None
    data = configurable if isinstance(configurable, Mapping) else {}
    value = str(data.get('run_id') or '').strip()
    return value or None


def _elapsed_ms(started: float) -> float:
    """Перевести монотонное время в миллисекунды."""
    return round((time.monotonic() - started) * 1000, 3)
