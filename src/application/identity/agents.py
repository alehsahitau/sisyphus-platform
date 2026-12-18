"""Каталог продуктовых агентов для выбора в чате.

Состав приходит из composition root: application не импортирует `agent_core`,
а `AgentSpec.metadata` уже держит `ui_label`/`ui_starter_*`. Запрос отдаёт
нормализованные DTO, поэтому UI выбирает агента и заполняет черновик, не зная
ни реестра, ни спецификаций.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ['AgentOption', 'ListAgentOptionsQuery']


@dataclass(frozen=True, slots=True)
class AgentOption:
    """Один вариант выбора агента в стартовом экране чата.

    Attributes:
        agent_id: Идентификатор агента; уходит в `modes['agent']` при ходе.
        label: Короткая подпись переключателя (`ui_label` спеки).
        starter_label: Описание стартового сценария (`ui_starter_label`).
        starter_message: Готовый запрос в черновик (`ui_starter_message`).
        is_default: Агент по умолчанию: серверный fallback при пустом выборе.
    """

    agent_id: str
    label: str
    starter_label: str
    starter_message: str
    is_default: bool = False


class ListAgentOptionsQuery:
    """Вернуть декларативный каталог агентов, собранный composition root'ом."""

    def __init__(self, *, options: Sequence[AgentOption]) -> None:
        """Собрать запрос.

        Args:
            options: Варианты выбора в порядке показа.
        """
        self._options = tuple(options)

    async def execute(self) -> tuple[AgentOption, ...]:
        """Отдать каталог как есть: источник данных для UI — прикладной слой."""
        return self._options
