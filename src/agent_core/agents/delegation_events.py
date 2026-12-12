"""Мост событий стриминга субагента к исполнителю запуска.

`CompiledSubAgent` собирается один раз при сборке агента и живёт в реестре,
поэтому исполнитель не может передать свой callback в конструктор обёртки.
Мост — `ContextVar`: исполнитель выставляет приёмник на время чтения потока, а
обёртка субагента пишет в него фрагменты ответа. Без приёмника обёртка работает
как раньше (`ainvoke` без стрима), поэтому тестовый и sync-пути не меняются.

Фрагменты передаются без маскирования и обрезки: это делает граница payload
прикладного слоя, где действуют правила PII и максимального размера события.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Protocol

__all__ = [
    'DelegationEventSink',
    'bind_delegation_sink',
    'current_delegation_sink',
    'reset_delegation_sink',
]


class DelegationEventSink(Protocol):
    """Приёмник событий обёртки субагента.

    `begin` сопоставляет запуск субагента с вызовом `task` и возвращает
    `call_id`; `None` означает, что пару найти не удалось и события без
    корреляции эмитить нельзя. `emit` получает `kind` каталога и сырые поля.
    """

    def begin(self, subagent: str) -> str | None:
        """Зарезервировать текущий вызов субагента и вернуть его `call_id`."""
        ...

    def emit(self, kind: str, payload: dict[str, Any]) -> None:
        """Передать событие субагента исполнителю запуска."""
        ...


_SINK: ContextVar[DelegationEventSink | None] = ContextVar('sisyphus_delegation_event_sink', default=None)


def current_delegation_sink() -> DelegationEventSink | None:
    """Вернуть приёмник, выставленный исполнителем для текущего запуска."""
    return _SINK.get()


def bind_delegation_sink(sink: DelegationEventSink | None) -> DelegationEventSink | None:
    """Выставить приёмник и вернуть previous-value для восстановления."""
    previous = _SINK.get()
    _SINK.set(sink)
    return previous


def reset_delegation_sink(previous: DelegationEventSink | None) -> None:
    """Восстановить previous-value; token-reset не переживает смену Context."""
    _SINK.set(previous)
