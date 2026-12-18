"""Порты screening-сценария: адаптер модели и приёмник наблюдаемости.

Модель оценивает вызов и возвращает типизированный ответ; сценарий не знает ни
HTTP, ни LangChain. Наблюдаемость получает структурное событие и тоже не влияет
на исход решения.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from src.application.screening.contracts import DecisionRequest, DecisionResult, ScreeningEvent

__all__ = ['ScreeningModelPort', 'ScreeningObserverPort']


@runtime_checkable
class ScreeningModelPort(Protocol):
    """Оценка вызова дешёвой моделью в пределах дедлайна."""

    async def evaluate(self, request: DecisionRequest, *, deadline_s: float) -> DecisionResult:
        """Вернуть вероятностный ответ; превышение дедлайна — исключение адаптера."""
        ...


@runtime_checkable
class ScreeningObserverPort(Protocol):
    """Приёмник событий наблюдаемости screening-слоя."""

    def record(self, event: ScreeningEvent) -> None:
        """Записать событие; сбой наблюдаемости не меняет решение."""
        ...
