"""Порт наблюдаемости жизненного цикла фоновых задач.

Прикладные сценарии сообщают только структурные поля (идентификаторы, статус,
ошибка, длительности). Тексты инструкций и результатов в атрибуты не передаются:
наблюдаемость остаётся метаданными, а не копией пользовательского контура.
"""

from __future__ import annotations

from contextlib import nullcontext
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Mapping
    from contextlib import AbstractContextManager

__all__ = [
    'NullSubagentTelemetry',
    'SubagentSpanHandle',
    'SubagentTelemetryPort',
]


@runtime_checkable
class SubagentSpanHandle(Protocol):
    """Ручка активного спана для добавления итоговых атрибутов."""

    def set_attribute(self, key: str, value: object) -> None:
        """Записать примитивный атрибут спана."""
        ...


@runtime_checkable
class SubagentTelemetryPort(Protocol):
    """Создание спанов фоновых задач поверх общего трейсинга процесса."""

    def span(
        self,
        name: str,
        attributes: Mapping[str, object] | None = None,
    ) -> AbstractContextManager[SubagentSpanHandle | None]:
        """Открыть спан `subagent_task.*` на время операции."""
        ...


class NullSubagentTelemetry:
    """Реализация по умолчанию: не создаёт спанов и ничего не пишет."""

    def span(
        self,
        name: str,
        attributes: Mapping[str, object] | None = None,
    ) -> AbstractContextManager[SubagentSpanHandle | None]:
        """Вернуть пустой контекст без побочных эффектов."""
        del name, attributes
        return nullcontext(None)
