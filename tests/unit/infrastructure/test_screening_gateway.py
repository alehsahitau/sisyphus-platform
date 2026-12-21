"""Шлюз screening: kill, бюджет, дедуп, сэмплинг, shadow и fail-open.

Проверки идут через настоящий `ScreeningService` и fake-модель: интересует
решение слоя и число инференций, а не внутренние вызовы адаптера.
"""

from __future__ import annotations

import contextlib
import hashlib
from typing import TYPE_CHECKING, Any

from src.agent_core.agents.middlewares.tool_screening import ScreeningVerdict, ToolScreeningRequest
from src.application.screening.contracts import (
    AbstainReason,
    BinaryQuestion,
    DecisionResult,
    ScreeningAction,
    ScreeningDecision,
    ScreeningEvent,
    ScreeningPolicy,
    ScreeningTaskPolicy,
)
from src.application.screening.service import EVENT_DECISION, EVENT_UNAVAILABLE, ScreeningService
from src.infrastructure.screening.fake import FakeScreeningModel
from src.infrastructure.screening.gateway import ScreeningTaskDefinition, ToolScreeningGateway, _outcome
from src.infrastructure.screening.observer import EVENT_BUDGET_EXHAUSTED, EVENT_KILLED

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Mapping

_TOOL = 'task_reviewer'
_QUESTION_ID = 'reviewer_gate'


class _Telemetry:
    """Приёмник событий и спанов: запоминает структурные события шлюза."""

    def __init__(self) -> None:
        self.events: list[ScreeningEvent] = []
        self.spans: list[dict[str, Any]] = []

    def record(self, event: ScreeningEvent) -> None:
        self.events.append(event)

    @contextlib.contextmanager
    def evaluate_span(self, attributes: Mapping[str, object]) -> Generator[Callable[[Mapping[str, object]], None]]:
        updates: dict[str, object] = {}
        self.spans.append({'attributes': dict(attributes), 'updates': updates})
        yield updates.update

    def codes(self) -> list[str]:
        return [event.code for event in self.events]


class _Runtime:
    """Рантайм-политика для тестов: снимки по очереди, kill и пределы."""

    def __init__(
        self,
        *,
        policies: list[ScreeningPolicy] | None = None,
        sample_rate: float = 1.0,
        max_calls_per_run: int = 20,
    ) -> None:
        self._policies = policies or [ScreeningPolicy(mode='shadow', policy_version='screening.v1')]
        self._snapshots = 0
        self._killed = False
        self._kill_reason: str | None = None
        self._sample_rate = sample_rate
        self._max_calls_per_run = max_calls_per_run

    @property
    def killed(self) -> bool:
        return self._killed

    @property
    def kill_reason(self) -> str | None:
        return self._kill_reason

    @property
    def sample_rate(self) -> float:
        return self._sample_rate

    @property
    def max_calls_per_run(self) -> int:
        return self._max_calls_per_run

    def snapshot(self) -> ScreeningPolicy:
        index = min(self._snapshots, len(self._policies) - 1)
        self._snapshots += 1
        return self._policies[index]

    def kill(self, reason: str) -> None:
        if not self._killed:
            self._killed = True
            self._kill_reason = reason


def _task(*, threshold: float = 0.8) -> ScreeningTaskDefinition:
    return ScreeningTaskDefinition(
        task_id=_QUESTION_ID,
        tool_names=frozenset({_TOOL}),
        questions=(
            BinaryQuestion(id=_QUESTION_ID, instructions='Нужен ли ревьюер качества?', version='reviewer-gate.v1'),
        ),
        policy=ScreeningTaskPolicy(task_id=_QUESTION_ID, accept_threshold=threshold, calibration_id='cal-1'),
    )


def _gateway(
    *,
    model: Any | None = None,
    runtime: _Runtime | None = None,
    telemetry: _Telemetry | None = None,
    tasks: Mapping[str, ScreeningTaskDefinition] | None = None,
) -> tuple[ToolScreeningGateway, Any, _Telemetry, _Runtime]:
    model = model or FakeScreeningModel()
    telemetry = telemetry or _Telemetry()
    runtime = runtime or _Runtime()
    gateway = ToolScreeningGateway(
        model=model,
        service=ScreeningService(deadline_s=0.5, max_questions=8, max_context_chars=4000),
        telemetry=telemetry,
        runtime=runtime,
        tasks=tasks if tasks is not None else {_QUESTION_ID: _task()},
        backend='fake',
    )
    return gateway, model, telemetry, runtime


def _request(
    *, run_id: str | None = 'run-1', tool_call_id: str = 'call-1', tool_name: str = _TOOL
) -> ToolScreeningRequest:
    return ToolScreeningRequest(
        run_id=run_id,
        agent_id='assistant',
        tool_name=tool_name,
        tool_call_id=tool_call_id,
        arg_keys=('draft', 'section'),
        args_digest='0123456789abcdef',
    )


class _RaisingModel:
    """Адаптер, который падает до ответа: сервис должен вернуть воздержание."""

    async def evaluate(self, request: Any, *, deadline_s: float) -> Any:
        del request, deadline_s
        raise RuntimeError('backend down')


class _KillingModel(FakeScreeningModel):
    """Модель, которая включает kill во время инференции."""

    def __init__(self, runtime: _Runtime) -> None:
        super().__init__(answers={_QUESTION_ID: {'accept': 0.1, 'reject': 0.9}})
        self._runtime = runtime

    async def evaluate(self, request: Any, *, deadline_s: float) -> DecisionResult:
        self._runtime.kill('late')
        return await super().evaluate(request, deadline_s=deadline_s)


async def test_unmonitored_tool_returns_baseline_without_model() -> None:
    """Инструмент вне таблицы задач не вызывает модель."""
    # Arrange
    gateway, model, telemetry, _ = _gateway()

    # Act
    outcome = await gateway.assess_tool(_request(tool_name='read_document'))

    # Assert
    assert outcome.action is ScreeningVerdict.PASS
    assert model.calls == 0
    assert telemetry.events == []


async def test_kill_before_request_skips_inference_and_warns_once() -> None:
    """Kill до запроса даёт baseline без инференции и одно предупреждение."""
    # Arrange
    runtime = _Runtime()
    gateway, model, telemetry, _ = _gateway(runtime=runtime)
    runtime.kill('operator')

    # Act
    first = await gateway.assess_tool(_request(tool_call_id='call-1'))
    second = await gateway.assess_tool(_request(tool_call_id='call-2'))

    # Assert
    assert first.action is ScreeningVerdict.PASS
    assert second.action is ScreeningVerdict.PASS
    assert model.calls == 0
    assert telemetry.codes() == [EVENT_KILLED]


async def test_kill_after_response_does_not_apply_block() -> None:
    """Поздний kill понижает уже принятый `BLOCK` до baseline."""
    # Arrange
    runtime = _Runtime(policies=[ScreeningPolicy(mode='enforce', policy_version='screening.v1')])
    gateway, _, telemetry, _ = _gateway(model=_KillingModel(runtime), runtime=runtime)

    # Act
    outcome = await gateway.assess_tool(_request())

    # Assert
    assert outcome.action is ScreeningVerdict.PASS
    assert runtime.killed is True
    decision_events = [event for event in telemetry.events if event.code == EVENT_DECISION]
    assert decision_events[0].would_block is True


async def test_budget_exhaustion_returns_baseline_and_warns_once() -> None:
    """После предела инференций слой не оценивает вызов и предупреждает один раз."""
    # Arrange
    gateway, model, telemetry, _ = _gateway(runtime=_Runtime(max_calls_per_run=2))

    # Act
    outcomes = [await gateway.assess_tool(_request(tool_call_id=f'call-{index}')) for index in range(3)]

    # Assert
    assert model.calls == 2
    assert [outcome.action for outcome in outcomes] == [ScreeningVerdict.PASS] * 3
    budget_events = [event for event in telemetry.events if event.code == EVENT_BUDGET_EXHAUSTED]
    assert len(budget_events) == 1
    assert budget_events[0].reason is AbstainReason.LIMITS


async def test_repeated_call_reuses_decision_without_second_inference() -> None:
    """Повтор пары `(run, tool_call_id)` переиспользует решение модели."""
    # Arrange
    gateway, model, _, _ = _gateway()

    # Act
    first = await gateway.assess_tool(_request())
    second = await gateway.assess_tool(_request())

    # Assert
    assert model.calls == 1
    assert first == second


async def test_policy_snapshot_is_pinned_per_run() -> None:
    """Снимок политики фиксируется на запуске и не меняется посреди прогона."""
    # Arrange: второй снимок того же запуска был бы enforce.
    runtime = _Runtime(
        policies=[
            ScreeningPolicy(mode='shadow', policy_version='screening.v1'),
            ScreeningPolicy(mode='enforce', policy_version='screening.v1'),
        ]
    )
    gateway, model, _, _ = _gateway(
        model=FakeScreeningModel(answers={_QUESTION_ID: {'accept': 0.1, 'reject': 0.9}}),
        runtime=runtime,
    )

    # Act: тот же запуск — новое решение, другой запуск — новое правило.
    first = await gateway.assess_tool(_request(run_id='run-1', tool_call_id='call-1'))
    second = await gateway.assess_tool(_request(run_id='run-1', tool_call_id='call-2'))
    third = await gateway.assess_tool(_request(run_id='run-2', tool_call_id='call-3'))

    # Assert
    assert model.calls == 3
    assert first.action is ScreeningVerdict.PASS
    assert second.action is ScreeningVerdict.PASS
    assert third.action is ScreeningVerdict.BLOCK


async def test_sampling_is_deterministic_by_run_and_call() -> None:
    """Сэмплинг зависит только от пары `(run, call)`, а не от времени."""
    # Arrange
    rate = 0.5
    run_key, call_id = 'run-1', 'call-1'
    fraction = int.from_bytes(hashlib.sha256(f'{run_key}:{call_id}'.encode()).digest()[:8], 'big') / float(1 << 64)
    expected_calls = 1 if fraction < rate else 0
    gateway, model, _, _ = _gateway(runtime=_Runtime(sample_rate=rate))

    # Act
    outcome = await gateway.assess_tool(_request(run_id=run_key, tool_call_id=call_id))

    # Assert
    assert model.calls == expected_calls
    assert outcome.action is ScreeningVerdict.PASS


async def test_shadow_reports_would_block_without_blocking() -> None:
    """В shadow решение считается, но порт всегда получает `PASS`."""
    # Arrange
    gateway, model, telemetry, _ = _gateway(
        model=FakeScreeningModel(answers={_QUESTION_ID: {'accept': 0.1, 'reject': 0.9}}),
        runtime=_Runtime(policies=[ScreeningPolicy(mode='shadow', policy_version='screening.v1')]),
    )

    # Act
    outcome = await gateway.assess_tool(_request())

    # Assert
    assert outcome.action is ScreeningVerdict.PASS
    assert model.calls == 1
    decision_events = [event for event in telemetry.events if event.code == EVENT_DECISION]
    assert decision_events[0].would_block is True
    assert telemetry.spans[0]['updates']['would_block'] is True


async def test_missing_run_id_does_not_fail() -> None:
    """Вне графа `run_id` может отсутствовать: слой работает без ошибки."""
    # Arrange
    gateway, model, _, _ = _gateway()

    # Act
    outcome = await gateway.assess_tool(_request(run_id=None))

    # Assert
    assert outcome.action is ScreeningVerdict.PASS
    assert model.calls == 1


async def test_model_failure_returns_baseline_with_event() -> None:
    """Сбой модели — baseline и событие недоступности, а не исключение."""
    # Arrange
    gateway, _, telemetry, _ = _gateway(model=_RaisingModel())

    # Act
    outcome = await gateway.assess_tool(_request())

    # Assert
    assert outcome.action is ScreeningVerdict.PASS
    unavailable = [event for event in telemetry.events if event.code == EVENT_UNAVAILABLE]
    assert len(unavailable) == 1
    assert unavailable[0].error_type == 'RuntimeError'


def test_block_message_has_no_call_arguments() -> None:
    """Текст отказа структурный: не содержит аргументов вызова."""
    # Arrange
    decision = ScreeningDecision(
        action=ScreeningAction.BLOCK,
        would_block=True,
        task_id=_QUESTION_ID,
        policy_version='screening.v1',
    )

    # Act
    outcome = _outcome(decision)

    # Assert
    assert outcome.action is ScreeningVerdict.BLOCK
    assert outcome.message
    assert 'SENTINEL-DOC-TEXT' not in outcome.message
    assert '0123456789abcdef' not in outcome.message
