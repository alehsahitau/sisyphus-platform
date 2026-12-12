"""Проверка артефакта цели по существующим хранилищам.

База не хранит артефакты целей: до появления версионированного хранилища
документов адаптер честно отвечает `False` для любого типа — цель не должна
проходить на ревью по неподтверждённой ссылке. Вертикаль, добавляющая
хранилище артефактов, подменяет этот адаптер собственным.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.domain.goal import GoalArtifactType

__all__ = ['FailClosedGoalArtifactAdapter']


class FailClosedGoalArtifactAdapter:
    """Fail-closed проверка: в базе нет хранилища артефактов."""

    async def exists(
        self,
        *,
        user_id: str,  # noqa: ARG002 - контракт порта; проверять владельца нечем
        artifact_type: GoalArtifactType,  # noqa: ARG002 - контракт порта
        artifact_ref: str,  # noqa: ARG002 - контракт порта
        version: int,  # noqa: ARG002 - контракт порта
    ) -> bool:
        """Вернуть `False`: подтверждённых артефактов в базовой поставке нет."""
        return False
