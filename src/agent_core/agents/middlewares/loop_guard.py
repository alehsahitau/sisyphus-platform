"""Защита от циклов: одинаковый вызов инструмента N раз подряд.

Зачем
-----
`recursion_limit` — ремень безопасности, а не детектор застревания: модель может
50 раз вызвать один и тот же read-инструмент с теми же аргументами и сжечь
бюджет, так и не изменив стратегию. Явный progress-predicate: повторяющийся
`tool + args` — признак цикла.
Контракт
--------
* Счётчик живёт в `ContextVar` и сбрасывается executor'ом перед стартом запуска
  (`reset_loop_guard`). LangSmith оборачивает вызовы инструментов в
  `asyncio.create_task`, поэтому хранится **мутабельный dict**, а не новый объект
  на каждый вызов: копия контекста копирует ссылку и видит обновления.
* Ключ включает `(agent_scope, thread_id, run_id, tool, sha256(args))`: одинаковые
  вызовы в разных запусках, разговорах и графах (родитель/саб-агент) не
  смешиваются.
* Порог по умолчанию — 5: первые четыре вызова исполняются (модель могла
  легитимно повторить чтение), пятый и последующие блокируются.
* Второй счётчик считается по имени инструмента без аргументов с порогом
  `threshold * 3`: он ловит вариативные циклы («тот же инструмент, чуть другие
  args»), которые иначе добивает `GraphRecursionError`. Оба счётчика живут в
  разных `ContextVar` и не смешиваются.
* Блокировка возвращает модели структурированный envelope `loop_detected` с
  `hint`, а не исключение: ошибка — это наблюдение, по которому можно сменить
  стратегию. Запуск помечается `degraded(stuck_loop)`; `BudgetFinalizeMiddleware`
  видит эту причину и на следующем вызове запрашивает synthesis без tools.
* Инструменты с побочными эффектами не блокируются: список передаёт composition
  root (обычно это ключи `interrupt_on`), иначе ложная блокировка сорвала бы
  уже подтверждённую операцию.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import ToolMessage

from src.agent_core.agents.middlewares.degraded import mark_degraded
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from langchain.agents.middleware.types import ToolCallRequest

_log = get_logger(__name__)

#: Порог одинаковых вызовов, после которого инструмент блокируется.
DEFAULT_LOOP_THRESHOLD = 5

#: Минимальный осмысленный порог: один вызов ещё не повтор.
MIN_LOOP_THRESHOLD = 2

#: Счётчики текущего запуска: `key -> число наблюдённых вызовов`.
_LOOP_COUNTS: ContextVar[dict[str, int] | None] = ContextVar('harness_loop_counts', default=None)

#: Счётчики по имени инструмента без учёта аргументов (вариативные циклы).
_LOOP_NAME_COUNTS: ContextVar[dict[str, int] | None] = ContextVar('harness_loop_name_counts', default=None)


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

        key = _call_key(request, name)
        counts = _counts()
        count = counts.get(key, 0) + 1
        counts[key] = count

        name_key = _name_key(request, name)
        name_counts = _name_counts()
        name_count = name_counts.get(name_key, 0) + 1
        name_counts[name_key] = name_count
        varied_threshold = self.threshold * 3

        if count < self.threshold and name_count < varied_threshold:
            return None

        repeated_identically = count >= self.threshold
        mark_degraded('stuck_loop')
        _log.warning(
            'обнаружен цикл повторных вызовов инструмента: вызов заблокирован',
            extra={
                'tool': name,
                'repeat_count': count,
                'repeat_kind': 'identical' if repeated_identically else 'varied',
                'name_repeat_count': name_count,
                'threshold': self.threshold,
                'varied_threshold': varied_threshold,
                'args_digest': key.rsplit(':', 1)[-1][:16],
            },
        )
        tool_call_id = str(request.tool_call.get('id') or '')
        payload = {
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
            'message': (
                f'Инструмент {name!r} вызван одинаково {count} раз; вызов заблокирован.'
                if repeated_identically
                else f'Инструмент {name!r} вызывался {name_count} раз с разными аргументами; вызов заблокирован.'
            ),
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


def _call_key(request: ToolCallRequest, name: str) -> str:
    """Построить ключ `(scope, thread, run, tool, args-digest)` для счётчика."""
    configurable = _configurable(request)
    scope = str(configurable.get('agent_scope') or 'root')
    thread_id = str(configurable.get('thread_id') or '')
    run_id = str(configurable.get('run_id') or '')
    canonical = json.dumps(
        request.tool_call.get('args') or {},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    digest = hashlib.sha256(canonical.encode('utf-8')).hexdigest()
    return f'{scope}|{thread_id}|{run_id}|{name}|{digest}'


def _name_key(request: ToolCallRequest, name: str) -> str:
    """Построить ключ `(scope, thread, run, tool)` без аргументов для вариативных повторов."""
    configurable = _configurable(request)
    scope = str(configurable.get('agent_scope') or 'root')
    thread_id = str(configurable.get('thread_id') or '')
    run_id = str(configurable.get('run_id') or '')
    return f'{scope}|{thread_id}|{run_id}|{name}'


def _configurable(request: ToolCallRequest) -> Mapping[str, Any]:
    """Достать `configurable` из runtime, устойчиво к `None` и упрощённым мокам."""
    runtime = getattr(request, 'runtime', None)
    config = getattr(runtime, 'config', None)
    if not isinstance(config, Mapping):
        return {}
    value = config.get('configurable')
    return value if isinstance(value, Mapping) else {}


def reset_loop_guard() -> None:
    """Сбросить счётчики циклов перед новым запуском (вызывает executor)."""
    _LOOP_COUNTS.set({})
    _LOOP_NAME_COUNTS.set({})


def _counts() -> dict[str, int]:
    """Вернуть мутабельный dict текущего контекста, создав его при необходимости."""
    counts = _LOOP_COUNTS.get()
    if counts is None:
        counts = {}
        _LOOP_COUNTS.set(counts)
    return counts


def _name_counts() -> dict[str, int]:
    """Вернуть мутабельный dict счётчиков по имени инструмента."""
    counts = _LOOP_NAME_COUNTS.get()
    if counts is None:
        counts = {}
        _LOOP_NAME_COUNTS.set(counts)
    return counts


def loop_guard_counts() -> dict[str, int]:
    """Вернуть копию точных счётчиков текущего запуска (для тестов и диагностики)."""
    return dict(_counts())


def loop_guard_name_counts() -> dict[str, int]:
    """Вернуть копию счётчиков по имени инструмента (вариативные циклы)."""
    return dict(_name_counts())


__all__ = [
    'DEFAULT_LOOP_THRESHOLD',
    'MIN_LOOP_THRESHOLD',
    'LoopGuardMiddleware',
    'loop_guard_counts',
    'loop_guard_name_counts',
    'reset_loop_guard',
]
