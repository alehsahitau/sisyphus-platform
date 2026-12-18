"""Сервис screening: воздержание при сбоях и различие shadow/enforce.

Сервис — единственное место, где вероятностный ответ модели превращается в
действие. Ошибка адаптера, таймаут и нарушение контракта не должны выглядеть
как «пропустить»: каждый исход получает причину воздержания и наблюдаемое
событие без аргументов инструмента.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from src.application.screening import (
    AbstainReason,
    BinaryQuestion,
    DecisionAnswer,
    DecisionRequest,
    DecisionResult,
    ScreeningAction,
    ScreeningContractError,
    ScreeningEvent,
    ScreeningModelPort,
    ScreeningObserverPort,
    ScreeningPolicy,
    ScreeningService,
    ScreeningTaskPolicy,
)

if TYPE_CHECKING:
    from typing import Literal


class _FakeModel:
    """Детерминированный адаптер: результат, исключение или задержка."""

    def __init__(
        self,
        *,
        result: DecisionResult | None = None,
        error: BaseException | None = None,
        delay_s: float = 0.0,
    ) -> None:
        self._result = result
        self._error = error
        self._delay_s = delay_s
        self.calls: list[tuple[DecisionRequest, float]] = []

    async def evaluate(self, request: DecisionRequest, *, deadline_s: float) -> DecisionResult:
        self.calls.append((request, deadline_s))
        if self._delay_s:
            await asyncio.sleep(self._delay_s)
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return self._result


class _RecordingObserver:
    """Собирает события наблюдаемости для проверки исхода."""

    def __init__(self, *, fail: bool = False) -> None:
        self._fail = fail
        self.events: list[ScreeningEvent] = []

    def record(self, event: ScreeningEvent) -> None:
        if self._fail:
            raise RuntimeError('observer down')
        self.events.append(event)


def _request() -> DecisionRequest:
    return DecisionRequest(
        task_id='reviewer_gate',
        state={'tool': 'read_document'},
        questions=(BinaryQuestion(id='q1', instructions='Вызов уместен?', version='v1'),),
        context_digest='digest',
    )


def _result(*, accept: float = 0.9) -> DecisionResult:
    return DecisionResult(
        answers=(
            DecisionAnswer(
                question_id='q1',
                raw_probabilities={'accept': accept, 'reject': 1 - accept},
                probabilities={'accept': accept, 'reject': 1 - accept},
                calibration_id=None,
            ),
        ),
        provider='fake',
        model_revision='rev-1',
        readout_revision='readout-1',
        input_tokens=10,
        latency_ms=1.0,
    )


def _policy(*, mode: Literal['shadow', 'enforce'] = 'shadow') -> ScreeningPolicy:
    return ScreeningPolicy(mode=mode, policy_version='screening.v1')


def _task_policy(*, threshold: float = 0.8) -> ScreeningTaskPolicy:
    return ScreeningTaskPolicy(
        task_id='reviewer_gate',
        accept_threshold=threshold,
        calibration_id='calib-1',
    )


def _service() -> ScreeningService:
    return ScreeningService(deadline_s=0.05, max_questions=4, max_context_chars=200)


async def test_timeout_abstains_with_timeout_reason() -> None:
    """Истёкший deadline — воздержание, а не зависание и не исключение."""
    observer = _RecordingObserver()

    decision = await _service().screen(
        _request(),
        policy=_policy(),
        task_policy=_task_policy(),
        model=_FakeModel(delay_s=1.0),
        observer=observer,
    )

    assert decision.action is ScreeningAction.ABSTAIN
    assert decision.abstain_reason is AbstainReason.TIMEOUT
    assert decision.would_block is False


async def test_cancellation_propagates() -> None:
    """Отмена запуска не превращается в fallback: исполнитель должен её увидеть."""
    with pytest.raises(asyncio.CancelledError):
        await _service().screen(
            _request(),
            policy=_policy(),
            task_policy=_task_policy(),
            model=_FakeModel(error=asyncio.CancelledError()),
            observer=_RecordingObserver(),
        )


async def test_adapter_error_abstains_and_records_event() -> None:
    """Сбой адаптера — `unavailable` с типом ошибки и без аргументов вызова."""
    observer = _RecordingObserver()

    decision = await _service().screen(
        _request(),
        policy=_policy(),
        task_policy=_task_policy(),
        model=_FakeModel(error=RuntimeError('adapter down')),
        observer=observer,
    )

    assert decision.action is ScreeningAction.ABSTAIN
    assert decision.abstain_reason is AbstainReason.UNAVAILABLE
    assert len(observer.events) == 1
    event = observer.events[0]
    assert event.code == 'screening_unavailable'
    assert event.error_type == 'RuntimeError'
    assert not hasattr(event, 'args')


async def test_invalid_response_abstains_with_limits_and_records_event() -> None:
    """Нарушение контракта ответа — воздержание по LIMITS, не попытка «исправить»."""
    observer = _RecordingObserver()
    invalid = DecisionResult(
        answers=(
            DecisionAnswer(
                question_id='q1',
                raw_probabilities={'accept': 0.9},
                probabilities={'accept': 0.9},
                calibration_id=None,
            ),
        ),
        provider='fake',
        model_revision='rev-1',
        readout_revision='readout-1',
        input_tokens=None,
        latency_ms=1.0,
    )

    decision = await _service().screen(
        _request(),
        policy=_policy(),
        task_policy=_task_policy(),
        model=_FakeModel(result=invalid),
        observer=observer,
    )

    assert decision.action is ScreeningAction.ABSTAIN
    assert decision.abstain_reason is AbstainReason.LIMITS
    assert [event.code for event in observer.events] == ['screening_invalid_response']


async def test_shadow_mode_reports_would_block_but_passes() -> None:
    """В shadow порог не применяется: решение видно, действие — всегда PASS."""
    decision = await _service().screen(
        _request(),
        policy=_policy(mode='shadow'),
        task_policy=_task_policy(threshold=0.8),
        model=_FakeModel(result=_result(accept=0.1)),
        observer=_RecordingObserver(),
    )

    assert decision.action is ScreeningAction.PASS
    assert decision.would_block is True
    assert decision.accept_probability == pytest.approx(0.1)


async def test_enforce_mode_blocks_below_threshold() -> None:
    """Deny-ветка проверяется значением политики: config в v1 enforce не отдаёт."""
    decision = await _service().screen(
        _request(),
        policy=_policy(mode='enforce'),
        task_policy=_task_policy(threshold=0.8),
        model=_FakeModel(result=_result(accept=0.1)),
        observer=_RecordingObserver(),
    )

    assert decision.action is ScreeningAction.BLOCK
    assert decision.would_block is True


async def test_enforce_mode_passes_above_threshold() -> None:
    """Высокая вероятность accept оставляет вызов в силе и в enforce."""
    decision = await _service().screen(
        _request(),
        policy=_policy(mode='enforce'),
        task_policy=_task_policy(threshold=0.8),
        model=_FakeModel(result=_result(accept=0.95)),
        observer=_RecordingObserver(),
    )

    assert decision.action is ScreeningAction.PASS
    assert decision.would_block is False


async def test_observer_failure_does_not_change_decision() -> None:
    """Наблюдаемость — не путь принятия решения: её сбой не отменяет исход."""
    decision = await _service().screen(
        _request(),
        policy=_policy(),
        task_policy=_task_policy(),
        model=_FakeModel(result=_result(accept=0.9)),
        observer=_RecordingObserver(fail=True),
    )

    assert decision.action is ScreeningAction.PASS


async def test_service_requires_matching_task_ids() -> None:
    """Политика задачи и запрос обязаны говорить об одной задаче."""
    with pytest.raises(ValueError, match='политика задачи'):
        await _service().screen(
            _request(),
            policy=_policy(),
            task_policy=ScreeningTaskPolicy(task_id='other', accept_threshold=0.8, calibration_id='c'),
            model=_FakeModel(result=_result()),
            observer=_RecordingObserver(),
        )


def test_ports_are_runtime_checkable() -> None:
    """Фейки теста структурно удовлетворяют портам сервиса."""
    model: ScreeningModelPort = _FakeModel(result=_result())
    observer: ScreeningObserverPort = _RecordingObserver()

    assert model is not None
    assert observer is not None


def test_contract_error_carries_reason() -> None:
    """Типизированная ошибка контракта хранит причину воздержания."""
    error = ScreeningContractError('битый ответ', reason=AbstainReason.LIMITS)

    assert error.reason is AbstainReason.LIMITS
