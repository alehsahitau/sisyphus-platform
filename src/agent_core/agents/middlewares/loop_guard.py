"""Защита от циклов: повторяющийся вызов инструмента с теми же аргументами.

Зачем
-----
`recursion_limit` — ремень безопасности, а не детектор застревания: модель может
много раз вызвать один и тот же read-инструмент с теми же аргументами и сжечь
бюджет, так и не изменив стратегию. Повторяющийся канонический `tool + args` —
признак цикла; разные аргументы — новая работа.

Контракт
--------
* Счётчик живёт в мутабельном состоянии запуска, привязанном к `ContextVar`, и
  сбрасывается executor'ом перед стартом запуска (`reset_loop_guard`). LangSmith
  оборачивает вызовы инструментов в `asyncio.create_task`, поэтому хранится
  **мутабельный объект**, а не новый на каждый вызов: копия контекста копирует
  ссылку и видит обновления.
* Ключ включает `(agent_scope, thread_id, run_id, tool, sha256(args))`: одинаковые
  вызовы в разных запусках, разговорах и графах (родитель/саб-агент) не
  смешиваются. Счётчик точных вызовов накопительный за запуск и не сбрасывается
  после блокировки.
* Порог по умолчанию — 10: первые девять вызовов исполняются, десятый и
  последующие блокируются.
* Первая блокировка восстанавливаема: модель получает envelope `loop_detected`
  с подсказкой сменить стратегию, а запуск не деградирует — следующий вызов
  модели сохраняет инструменты. Второй заблокированный вызов в том же
  `(agent_scope, thread_id, run_id)` (тот же ключ или другой) помечает запуск
  `degraded(stuck_loop)`; `BudgetFinalizeMiddleware` видит эту причину и на
  следующем вызове модели запрашивает synthesis без tools.
* Мутация счётчиков и нарушений защищена `threading.Lock`: синхронный ToolNode
  может исполнять вызовы параллельно, а обработчик инструмента вызывается вне
  блокировки.
* Инструменты с побочными эффектами не блокируются: список передаёт composition
  root (обычно это ключи `interrupt_on`), иначе ложная блокировка сорвала бы
  уже подтверждённую операцию.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Mapping
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import ToolMessage

from src.agent_core.agents.middlewares.degraded import mark_degraded
from src.agent_core.agents.settings import CAPABILITY_DEFAULTS
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from langchain.agents.middleware.types import ToolCallRequest

_log = get_logger(__name__)

#: Порог одинаковых вызовов, начиная с которого инструмент блокируется.
DEFAULT_LOOP_THRESHOLD = CAPABILITY_DEFAULTS.loop_guard_threshold

#: Минимальный осмысленный порог: один вызов ещё не повтор.
MIN_LOOP_THRESHOLD = 2


class _LoopGuardState:
    """Мутабельное состояние guard'а, общее для копий контекста запуска."""

    __slots__ = ('counts', 'lock', 'violations')

    def __init__(self) -> None:
        """Создать пустые счётчики и мьютекс для параллельных вызовов."""
        self.lock = threading.Lock()
        self.counts: dict[str, int] = {}
        self.violations: dict[tuple[str, str, str], int] = {}


#: Состояние текущего запуска: счётчики точных вызовов и нарушения по scope.
_LOOP_STATE: ContextVar[_LoopGuardState | None] = ContextVar('harness_loop_guard_state', default=None)


class LoopGuardMiddleware(AgentMiddleware[Any, Any, Any]):
    """Блокировать повторяющиеся вызовы одного инструмента с теми же аргументами.

    Attributes:
        threshold: Число одинаковых вызовов, начиная с которого вызов блокируется.
        guarded_tools: Явный allow-list имён; `None` — все инструменты, кроме side-effect.
    """

    name = 'LoopGuardMiddleware'

    def __init__(
        self,
        *,
        threshold: int = DEFAULT_LOOP_THRESHOLD,
        tools: Sequence[str] | None = None,
        side_effect_tools: Sequence[str] = (),
    ) -> None:
        """Собрать guard.

        Args:
            threshold: Порог одинаковых вызовов (`>= 2`).
            tools: Имена инструментов, к которым применяется guard; `None` —
                все, кроме `side_effect_tools`.
            side_effect_tools: Инструменты, повтор которых контролируют HITL и
                журнал операций, а не loop-guard.

        Raises:
            ValueError: Если порог меньше 2.
        """
        super().__init__()
        if threshold < MIN_LOOP_THRESHOLD:
            raise ValueError(f'threshold должен быть >= {MIN_LOOP_THRESHOLD}, получено {threshold}')
        self.threshold = threshold
        self.guarded_tools = tuple(tools) if tools is not None else None
        self.side_effect_tools = frozenset(side_effect_tools)

    def wrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Any],
    ) -> Any:
        """Посчитать вызов и либо исполнить инструмент, либо вернуть `loop_detected`."""
        blocked = self._observe(request)
        if blocked is not None:
            return blocked
        return handler(request)

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[Any]],
    ) -> Any:
        """Асинхронный вариант `wrap_tool_call`."""
        blocked = self._observe(request)
        if blocked is not None:
            return blocked
        return await handler(request)

    def _observe(self, request: ToolCallRequest) -> ToolMessage | None:
        """Увеличить счётчик и вернуть блокирующий `ToolMessage`, если порог достигнут."""
        name = str(request.tool_call.get('name') or 'unknown_tool')
        if not self._guards(name):
            return None

        scope, thread_id, run_id = _scope_fields(request)
        key = _call_key(request, name)
        digest = key.rsplit('|', 1)[-1]
        state = _state()
        with state.lock:
            count = state.counts.get(key, 0) + 1
            state.counts[key] = count
            blocked = count >= self.threshold
            violation_count = 0
            if blocked:
                scope_key = (scope, thread_id, run_id)
                violation_count = state.violations.get(scope_key, 0) + 1
                state.violations[scope_key] = violation_count

        if not blocked:
            return None

        if violation_count > 1:
            mark_degraded('stuck_loop')
        _log.warning(
            'обнаружен цикл повторных вызовов инструмента: вызов заблокирован',
            extra={
                'tool': name,
                'scope': scope,
                'repeat_count': count,
                'threshold': self.threshold,
                'violation_count': violation_count,
                'args_digest': digest[:16],
            },
        )
        tool_call_id = str(request.tool_call.get('id') or '')
        payload: dict[str, Any] = {
            'status': 'error',
            'data': None,
            'error_code': 'loop_detected',
            'retryable': False,
            'impact': 'high',
            'alternatives': None,
            'hint': (
                'Этот инструмент уже вызывался много раз. Не повторяй его: '
                'используй другой инструмент, измени подход или сформулируй итог '
                'с указанием, чего не хватает.'
            ),
            'message': f'Инструмент {name!r} вызван одинаково {count} раз; вызов заблокирован.',
            'warnings': [],
            'truncated': False,
            'next_cursor': None,
            'provenance': {},
            'artifact_ref': None,
        }
        return ToolMessage(
            content=json.dumps(payload, ensure_ascii=False),
            tool_call_id=tool_call_id,
            name=name,
            status='error',
        )

    def _guards(self, name: str) -> bool:
        """Решить, применяется ли guard к инструменту."""
        if name in self.side_effect_tools:
            return False
        if self.guarded_tools is None:
            return True
        return name in self.guarded_tools


def _scope_fields(request: ToolCallRequest) -> tuple[str, str, str]:
    """Достать `(agent_scope, thread_id, run_id)` из runtime без падений на моках."""
    configurable = _configurable(request)
    scope = str(configurable.get('agent_scope') or 'root')
    thread_id = str(configurable.get('thread_id') or '')
    run_id = str(configurable.get('run_id') or '')
    return scope, thread_id, run_id


def _call_key(request: ToolCallRequest, name: str) -> str:
    """Построить ключ `(scope, thread, run, tool, args-digest)` для счётчика."""
    scope, thread_id, run_id = _scope_fields(request)
    canonical = json.dumps(
        request.tool_call.get('args') or {},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    digest = hashlib.sha256(canonical.encode('utf-8')).hexdigest()
    return f'{scope}|{thread_id}|{run_id}|{name}|{digest}'


def _configurable(request: ToolCallRequest) -> Mapping[str, Any]:
    """Достать `configurable` из runtime, устойчиво к `None` и упрощённым мокам."""
    runtime = getattr(request, 'runtime', None)
    config = getattr(runtime, 'config', None)
    if not isinstance(config, Mapping):
        return {}
    value = config.get('configurable')
    return value if isinstance(value, Mapping) else {}


def reset_loop_guard() -> None:
    """Сбросить счётчики и нарушения циклов перед новым запуском (вызывает executor)."""
    _LOOP_STATE.set(_LoopGuardState())


def _state() -> _LoopGuardState:
    """Вернуть мутабельное состояние текущего контекста, создав его при необходимости."""
    state = _LOOP_STATE.get()
    if state is None:
        state = _LoopGuardState()
        _LOOP_STATE.set(state)
    return state


def loop_guard_counts() -> dict[str, int]:
    """Вернуть копию точных счётчиков текущего запуска (для тестов и диагностики)."""
    state = _state()
    with state.lock:
        return dict(state.counts)


def loop_guard_violations() -> dict[tuple[str, str, str], int]:
    """Вернуть копию счётчиков заблокированных вызовов по `(scope, thread, run)`."""
    state = _state()
    with state.lock:
        return dict(state.violations)


__all__ = [
    'DEFAULT_LOOP_THRESHOLD',
    'MIN_LOOP_THRESHOLD',
    'LoopGuardMiddleware',
    'loop_guard_counts',
    'loop_guard_violations',
    'reset_loop_guard',
]
