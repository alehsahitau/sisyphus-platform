"""Порт проверки артефакта цели.

Цель не доверяет ссылке на слово: перед ревью сервер проверяет, что артефакт
существует, принадлежит владельцу и имеет указанную версию. Неизвестный тип
артефакта — `False`, а не «наверное, есть».
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from src.domain.goal import GoalArtifactType

__all__ = ['GoalArtifactPort']


@runtime_checkable
class GoalArtifactPort(Protocol):
    """Проверка существования проверяемого результата цели."""

    async def exists(
        self,
        *,
        user_id: str,
        artifact_type: GoalArtifactType,
        artifact_ref: str,
        version: int,
    ) -> bool:
        """Вернуть `True`, если артефакт доступен владельцу в указанной версии."""
        ...
