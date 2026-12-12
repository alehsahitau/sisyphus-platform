"""Модели проекции чата, не зависящие от событий и состояния.

Здесь живут только структуры данных: их одновременно используют редуктор чата
и адаптеры рабочей области, поэтому модуль не импортирует ни один из них.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ['SubagentCardView']


@dataclass(slots=True)
class SubagentCardView:
    """Карточка субагента: имя, статус, потоковый ответ и reasoning.

    Attributes:
        call_id: Идентификатор вызова `task`, связывающий события субагента.
        name: Санитизированное имя субагента из `delegation.start`.
        status: `running`, `waiting`, `complete`, `error` или `cancelled`.
        content: Накопленный видимый текст ответа.
        reasoning: Накопленный thinking-контент (отдельно от ответа).
        reasoning_collapsed: `True`, пока reasoning показан свёрнутым.
    """

    call_id: str
    name: str
    status: str
    content: str
    reasoning: str
    reasoning_collapsed: bool = True
