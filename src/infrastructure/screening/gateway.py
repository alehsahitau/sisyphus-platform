"""Шлюз screening-слоя: перевод вызова инструмента в вероятностное решение.

Шлюз соединяет ядро и прикладной сценарий: он знает продуктовые имена
инструментов (таблица приходит из composition root), но не знает, каким
бэкендом считается решение. Он держит политику запуска, бюджет инференций,
дедупликацию повторных вызовов и kill switch. Любой сбой слоя — baseline:
screening не является контролем доступа и не должен снимать вызов при отказе.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Final, Protocol

from src.agent_core.agents.middlewares.tool_screening import (
    ScreeningVerdict,
    ToolScreeningOutcome,
    ToolScreeningRequest,
)
from src.application.screening.contracts import (
    AbstainReason,
    DecisionRequest,
    ScreeningAction,
    ScreeningDecision,
    ScreeningEvent,
    ScreeningPolicy,
    ScreeningTaskPolicy,
)
from src.application.screening.service import EVENT_UNAVAILABLE, ScreeningService
from src.infrastructure.logging import get_logger
from src.infrastructure.screening.observer import EVENT_BUDGET_EXHAUSTED, EVENT_KILLED

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.application.screening.contracts import Question
    from src.application.screening.ports import ScreeningModelPort
    from src.infrastructure.screening.observer import ScreeningTelemetry

__all__ = ['ScreeningPolicyRuntime', 'ScreeningTaskDefinition', 'ToolScreeningGateway']

_log = get_logger(__name__)

#: Ключ запуска вне графа: `run_id` может отсутствовать у прямого вызова.
_NO_RUN: Final[str] = '<no-run>'

#: Пределы кэшей: процесс обслуживает много запусков, состояние не должно расти.
_POLICY_CACHE_SIZE: Final[int] = 512
_DECISION_CACHE_SIZE: Final[int] = 1024
_BUDGET_CACHE_SIZE: Final[int] = 512

#: Знаменатель детерминированного сэмплинга: первые 8 байт sha256.
_UINT64: Final[float] = float(1 << 64)

#: Структурный отказ агенту: без аргументов вызова и без текста пользователя.
_BLOCK_MESSAGE: Final[str] = (
    'Вызов снят screening-слоем: предварительная проверка не подтвердила необходимость. '
    'Перестрой план без этого вызова.'
)


@dataclass(frozen=True, slots=True)
class ScreeningTaskDefinition:
    """Задача слоя: какие инструменты она наблюдает, вопросы и порог.

    `task_id` приходит из конфигурации и сравнивается без учёта регистра.
    Вопросы — данные поставки: слой не хранит продуктовых формулировок.
    """

    task_id: str
    tool_names: frozenset[str]
    questions: tuple[Question, ...]
    policy: ScreeningTaskPolicy


class ScreeningPolicyRuntime(Protocol):
    """Рантайм-состояние слоя, от которого шлюзу нужны снимок, kill и пределы."""

    @property
    def killed(self) -> bool:
        """Включён ли kill switch."""
        ...

    @property
    def sample_rate(self) -> float:
        """Доля оцениваемых вызовов."""
        ...

    @property
    def max_calls_per_run(self) -> int:
        """Предел инференций на запуск."""
        ...

    def snapshot(self) -> ScreeningPolicy:
        """Вернуть снимок политики для запуска."""
        ...


@dataclass(slots=True)
class _RunBudget:
    """Бюджет инференций одного запуска и признак уже отправленного предупреждения."""

    used: int = 0
    warned: bool = False


class ToolScreeningGateway:
    """Реализация `ToolScreeningPort` поверх прикладного `ScreeningService`."""

    def __init__(
        self,
        *,
        model: ScreeningModelPort,
        service: ScreeningService,
        telemetry: ScreeningTelemetry,
        runtime: ScreeningPolicyRuntime,
        tasks: Mapping[str, ScreeningTaskDefinition],
        backend: str = 'fake',
    ) -> None:
        """Собрать шлюз из адаптера модели, сервиса, наблюдаемости и политики.

        Args:
            model: Адаптер оценки вызова.
            service: Прикладной сценарий с валидацией ответа и воздержанием.
            telemetry: Приёмник событий и спана оценки.
            runtime: Снимок политики, пределы и kill switch.
            tasks: Определения задач по `task_id`; имена приводятся к нижнему
                регистру, инструмент не может принадлежать двум задачам.
            backend: Имя бэкенда для наблюдаемости.

        Raises:
            ValueError: Один инструмент привязан к нескольким задачам.
        """
        self._model = model
        self._service = service
        self._telemetry = telemetry
        self._runtime = runtime
        self._backend = backend
        self._tools: dict[str, ScreeningTaskDefinition] = {}
        for task in tasks.values():
            normalized = _normalize_task(task)
            for tool_name in normalized.tool_names:
                if tool_name in self._tools:
                    raise ValueError(f'screening: инструмент {tool_name!r} привязан к нескольким задачам')
                self._tools[tool_name] = normalized
        self._policies: OrderedDict[tuple[str, str], ScreeningPolicy] = OrderedDict()
        self._decisions: OrderedDict[tuple[str, str], ScreeningDecision] = OrderedDict()
        self._budgets: OrderedDict[str, _RunBudget] = OrderedDict()
        self._kill_notified = False
        self._lock = threading.Lock()

    async def assess_tool(self, request: ToolScreeningRequest) -> ToolScreeningOutcome:
        """Вернуть исход проверки; baseline при любом отказе слоя."""
        task = self._tools.get(request.tool_name)
        if task is None:
            return _baseline()
        run_key = request.run_id or _NO_RUN
        policy = self._pin_policy(run_key)
        if self._runtime.killed:
            self._emit_kill_once(task)
            return _baseline()
        decision = self._cached_decision(run_key, request.tool_call_id)
        if decision is None:
            if not self._sampled(run_key, request.tool_call_id):
                return _baseline()
            if not self._reserve_budget(run_key):
                self._emit_budget_once(run_key, task)
                return _baseline()
            evaluated = await self._evaluate(request, task, policy)
            if evaluated is None:
                return _baseline()
            self._store_decision(run_key, request.tool_call_id, evaluated)
            decision = evaluated
        return _outcome(self._respect_kill(decision))

    async def _evaluate(
        self,
        request: ToolScreeningRequest,
        task: ScreeningTaskDefinition,
        policy: ScreeningPolicy,
    ) -> ScreeningDecision | None:
        """Оценить вызов; сбой сервиса превращается в baseline и событие."""
        started = time.monotonic()
        decision_request = _decision_request(request, task)
        attributes: dict[str, object] = {
            'task_id': task.task_id,
            'policy_version': policy.policy_version,
            'calibration_id': task.policy.calibration_id,
            'mode': policy.mode,
            'backend': self._backend,
            'sampled': True,
            'tool.name': request.tool_name,
        }
        if request.agent_id:
            attributes['agent.name'] = request.agent_id
        try:
            with self._telemetry.evaluate_span(attributes) as update:
                decision = await self._service.screen(
                    decision_request,
                    policy=policy,
                    task_policy=task.policy,
                    model=self._model,
                    observer=self._telemetry,
                )
                update(
                    {
                        'verdict': _verdict(decision).value,
                        'would_block': decision.would_block,
                        'abstain_reason': decision.abstain_reason.value if decision.abstain_reason else None,
                        'latency_ms': _elapsed_ms(started),
                    }
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - сбой вероятностного фильтра не снимает вызов
            self._record(
                ScreeningEvent(
                    code=EVENT_UNAVAILABLE,
                    task_id=task.task_id,
                    action=ScreeningAction.ABSTAIN,
                    would_block=False,
                    reason=AbstainReason.UNAVAILABLE,
                    error_type=type(exc).__name__,
                )
            )
            return None
        return decision

    def _pin_policy(self, run_key: str) -> ScreeningPolicy:
        """Зафиксировать снимок политики на `(run, policy_version)` с LRU."""
        policy = self._runtime.snapshot()
        key = (run_key, policy.policy_version)
        with self._lock:
            cached = self._policies.get(key)
            if cached is not None:
                self._policies.move_to_end(key)
                return cached
            _bounded_set(self._policies, key, policy, _POLICY_CACHE_SIZE)
            return policy

    def _cached_decision(self, run_key: str, tool_call_id: str) -> ScreeningDecision | None:
        """Вернуть ранее принятое решение для того же вызова (retry/resume)."""
        key = (run_key, tool_call_id)
        with self._lock:
            cached = self._decisions.get(key)
            if cached is not None:
                self._decisions.move_to_end(key)
            return cached

    def _store_decision(self, run_key: str, tool_call_id: str, decision: ScreeningDecision) -> None:
        """Запомнить решение, чтобы повтор не вызвал модель второй раз."""
        with self._lock:
            _bounded_set(self._decisions, (run_key, tool_call_id), decision, _DECISION_CACHE_SIZE)

    def _reserve_budget(self, run_key: str) -> bool:
        """Зарезервировать инференцию в бюджете запуска; `False` — бюджет исчерпан."""
        with self._lock:
            state = self._budgets.get(run_key)
            if state is None:
                state = _RunBudget()
                _bounded_set(self._budgets, run_key, state, _BUDGET_CACHE_SIZE)
            if state.used >= self._runtime.max_calls_per_run:
                return False
            state.used += 1
            self._budgets.move_to_end(run_key)
            return True

    def _emit_budget_once(self, run_key: str, task: ScreeningTaskDefinition) -> None:
        """Предупредить об исчерпании бюджета один раз на запуск."""
        with self._lock:
            state = self._budgets.get(run_key)
            if state is None or state.warned:
                return
            state.warned = True
        self._record(
            ScreeningEvent(
                code=EVENT_BUDGET_EXHAUSTED,
                task_id=task.task_id,
                action=ScreeningAction.PASS,
                would_block=False,
                reason=AbstainReason.LIMITS,
            )
        )

    def _emit_kill_once(self, task: ScreeningTaskDefinition) -> None:
        """Предупредить о сработавшем kill switch один раз на процесс."""
        with self._lock:
            if self._kill_notified:
                return
            self._kill_notified = True
        self._record(
            ScreeningEvent(
                code=EVENT_KILLED,
                task_id=task.task_id,
                action=ScreeningAction.PASS,
                would_block=False,
                reason=AbstainReason.KILLED,
            )
        )

    def _sampled(self, run_key: str, tool_call_id: str) -> bool:
        """Детерминированно решить по паре `(run, call)`, оценивать ли вызов."""
        rate = self._runtime.sample_rate
        if rate >= 1.0:
            return True
        if rate <= 0.0:
            return False
        digest = hashlib.sha256(f'{run_key}:{tool_call_id}'.encode()).digest()
        return int.from_bytes(digest[:8], 'big') / _UINT64 < rate

    def _respect_kill(self, decision: ScreeningDecision) -> ScreeningDecision:
        """Поздний kill не применяет `BLOCK`: решение понижается до baseline."""
        if decision.action is ScreeningAction.BLOCK and self._runtime.killed:
            return replace(decision, action=ScreeningAction.PASS)
        return decision

    def _record(self, event: ScreeningEvent) -> None:
        """Записать событие слоя; сбой наблюдаемости не меняет решение."""
        try:
            self._telemetry.record(event)
        except Exception as exc:  # noqa: BLE001 - телеметрия не должна ронять сценарий
            _log.warning(
                'screening: событие не записано',
                extra={'event': event.code, 'error_type': type(exc).__name__},
            )


def _normalize_task(task: ScreeningTaskDefinition) -> ScreeningTaskDefinition:
    """Привести `task_id` задачи и её политики к нижнему регистру."""
    task_id = task.task_id.strip().lower()
    if task.policy.task_id == task_id and task.task_id == task_id:
        return task
    return replace(task, task_id=task_id, policy=replace(task.policy, task_id=task_id))


def _decision_request(request: ToolScreeningRequest, task: ScreeningTaskDefinition) -> DecisionRequest:
    """Собрать прикладной запрос из структурных признаков вызова."""
    state: dict[str, object] = {
        'tool_name': request.tool_name,
        'arg_keys': list(request.arg_keys),
        'args_digest': request.args_digest,
    }
    return DecisionRequest(
        task_id=task.task_id,
        state=state,
        questions=task.questions,
        context_digest=_context_digest(state),
    )


def _context_digest(state: Mapping[str, object]) -> str:
    """Посчитать дайджест структурного контекста запроса."""
    payload = json.dumps(dict(state), sort_keys=True, ensure_ascii=False, default=str, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()[:16]


def _verdict(decision: ScreeningDecision) -> ScreeningVerdict:
    """Перевести прикладное действие в вердикт ядра; всё, кроме отказа, — baseline."""
    return ScreeningVerdict.BLOCK if decision.action is ScreeningAction.BLOCK else ScreeningVerdict.PASS


def _outcome(decision: ScreeningDecision) -> ToolScreeningOutcome:
    """Собрать исход порта; текст отказа не содержит аргументов вызова."""
    verdict = _verdict(decision)
    message = _BLOCK_MESSAGE if verdict is ScreeningVerdict.BLOCK else ''
    return ToolScreeningOutcome(action=verdict, message=message)


def _baseline() -> ToolScreeningOutcome:
    """Вернуть baseline-исход: вызов исполняется без изменений."""
    return ToolScreeningOutcome(action=ScreeningVerdict.PASS, message='')


def _elapsed_ms(started: float) -> float:
    """Перевести монотонное время в миллисекунды для атрибута спана."""
    return round((time.monotonic() - started) * 1000, 3)


def _bounded_set[K, V](cache: OrderedDict[K, V], key: K, value: V, limit: int) -> None:
    """Положить значение в LRU-кэш и вытеснить старейшее сверх предела."""
    cache[key] = value
    while len(cache) > limit:
        cache.popitem(last=False)
