"""Рантайм-политика decision models: kill switch и бюджет вызовов на запуск.

Конфиг `DecisionModelsConfig` фиксируется на процесс, но оператор может
выключить слой без рестарта: `kill()` односторонний и проверяется на каждом
вызове классификатора. Включение middleware по-прежнему требует сборки графа
заново, потому что middleware добавляется в стек при компиляции.

Бюджет `max_calls_per_run` хранится в bounded LRU по `run_id`: процесс
обслуживает много запусков, и память не должна расти бесконечно.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from src.infrastructure.config.decision_models import DecisionModelsConfig

__all__ = [
    'NO_RUN_ID',
    'DecisionModelBudget',
    'DecisionModelRuntimePolicy',
    'DecisionModelRuntimeSnapshot',
]

_log = get_logger(__name__)

#: Ключ вызова вне графа: прямой вызов рантайма в тестах или утилите.
NO_RUN_ID: Final[str] = '<no-run>'

#: Предел числа запусков, для которых хранится счётчик бюджета.
DEFAULT_BUDGET_CAPACITY: Final[int] = 512


@dataclass(frozen=True, slots=True)
class DecisionModelRuntimeSnapshot:
    """Снимок политики для одного вызова классификатора."""

    enabled: bool
    killed: bool
    backend: str
    max_calls_per_run: int
    timeout_s: float

    @property
    def active(self) -> bool:
        """Разрешён ли вызов классификатора этим снимком."""
        return self.enabled and not self.killed


class DecisionModelRuntimePolicy:
    """Текущая политика слоя, kill switch и пределы вызова."""

    __slots__ = ('_backend', '_enabled', '_kill_reason', '_lock', '_max_calls_per_run', '_timeout_s')

    def __init__(self, config: DecisionModelsConfig) -> None:
        """Зафиксировать пределы конфига и начальное состояние политики."""
        self._enabled = config.enabled
        self._backend = config.backend
        self._max_calls_per_run = config.max_calls_per_run
        self._timeout_s = config.timeout_ms / 1000.0
        self._kill_reason: str | None = None
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        """Включён ли слой с учётом kill switch."""
        with self._lock:
            return self._enabled and self._kill_reason is None

    @property
    def killed(self) -> bool:
        """Сработал ли kill switch."""
        with self._lock:
            return self._kill_reason is not None

    @property
    def kill_reason(self) -> str | None:
        """Причина первого срабатывания kill switch либо `None`."""
        with self._lock:
            return self._kill_reason

    @property
    def backend(self) -> str:
        """Имя backend-классификатора для наблюдаемости."""
        return self._backend

    @property
    def max_calls_per_run(self) -> int:
        """Предел вызовов классификатора на один запуск."""
        return self._max_calls_per_run

    @property
    def timeout_s(self) -> float:
        """Таймаут одного вызова классификатора в секундах."""
        return self._timeout_s

    def is_killed(self) -> bool:
        """Вернуть состояние kill switch."""
        return self.killed

    def is_active(self) -> bool:
        """Разрешены ли вызовы классификатора сейчас."""
        return self.enabled

    def kill(self, reason: str = 'unspecified') -> None:
        """Выключить вызовы без рестарта; повтор сохраняет первую причину."""
        normalized = reason.strip() or 'unspecified'
        first = False
        with self._lock:
            if self._kill_reason is None:
                self._kill_reason = normalized
                first = True
        if first:
            _log.warning(
                'decision models: слой выключен kill switch',
                extra={
                    'code': 'decision_model_killed',
                    'backend': self._backend,
                    'run_id': None,
                    'duration_ms': None,
                    'error_type': None,
                },
            )

    def set_enabled(self, enabled: bool) -> None:
        """Переключить рантайм-флаг; kill switch остаётся односторонним."""
        with self._lock:
            self._enabled = enabled

    def snapshot(self) -> DecisionModelRuntimeSnapshot:
        """Вернуть согласованный снимок политики для одного вызова."""
        with self._lock:
            killed = self._kill_reason is not None
            return DecisionModelRuntimeSnapshot(
                enabled=self._enabled and not killed,
                killed=killed,
                backend=self._backend,
                max_calls_per_run=self._max_calls_per_run,
                timeout_s=self._timeout_s,
            )


@dataclass(slots=True)
class _RunBudgetState:
    """Счётчик вызовов одного запуска и признак уже отправленного WARNING."""

    used: int = 0
    warned: bool = False


class DecisionModelBudget:
    """Bounded LRU счётчиков вызовов по `run_id`."""

    __slots__ = ('_capacity', '_lock', '_runs')

    def __init__(self, capacity: int = DEFAULT_BUDGET_CAPACITY) -> None:
        """Создать хранилище бюджета с пределом числа записей.

        Raises:
            ValueError: Ёмкость меньше единицы.
        """
        if capacity < 1:
            raise ValueError('capacity бюджета decision models должен быть >= 1')
        self._capacity = capacity
        self._runs: OrderedDict[str, _RunBudgetState] = OrderedDict()
        self._lock = threading.Lock()

    def reserve(self, run_id: str | None, limit: int) -> bool:
        """Зарезервировать вызов; `False`, если лимит запуска исчерпан."""
        key = _run_key(run_id)
        with self._lock:
            state = self._runs.get(key)
            if state is None:
                state = _RunBudgetState()
                self._runs[key] = state
                _evict(self._runs, self._capacity)
            else:
                self._runs.move_to_end(key)
            if state.used >= limit:
                return False
            state.used += 1
            return True

    def mark_warned(self, run_id: str | None) -> bool:
        """Вернуть `True` только при первом предупреждении об исчерпании."""
        key = _run_key(run_id)
        with self._lock:
            state = self._runs.get(key)
            if state is None:
                state = _RunBudgetState()
                self._runs[key] = state
                _evict(self._runs, self._capacity)
            if state.warned:
                return False
            state.warned = True
            return True

    def used(self, run_id: str | None) -> int:
        """Вернуть число зарезервированных вызовов запуска."""
        key = _run_key(run_id)
        with self._lock:
            state = self._runs.get(key)
            return state.used if state is not None else 0


def _run_key(run_id: str | None) -> str:
    """Нормализовать ключ запуска; отсутствие id не отключает бюджет."""
    normalized = (run_id or '').strip()
    return normalized or NO_RUN_ID


def _evict(runs: OrderedDict[str, _RunBudgetState], capacity: int) -> None:
    """Вытеснить старейшие запуски сверх предела LRU."""
    while len(runs) > capacity:
        runs.popitem(last=False)
