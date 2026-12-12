"""Снимок рантайма для прикладного запроса диагностики.

Адаптер собирает `RuntimeStatus` из активных бэкендов и политик, чтобы UI не
читал `PersistenceHandle`, репозитории и политики напрямую. Источники передаёт
composition root: сам адаптер не создаёт и не заменяет зависимости.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.application.shared.dto import RuntimeStatus

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ['RuntimeStatusAdapter']


@dataclass(frozen=True, slots=True)
class RuntimeStatusAdapter:
    """Снимок режима исполнения и флагов подсистем.

    Attributes:
        execution_mode: Фактический режим исполнения после привязки хранилища.
        persistence_backend: Активный бэкенд персистентности LangGraph.
        storage_backend: Активный бэкенд хранилища приложения.
        proposals_backend: Активный бэкенд предложений HITL.
        memory_flags: `(чтение, запись, процедурные правила)` памяти.
        mcp_enabled: Включены ли пользовательские MCP-коннекторы.
        notifications_enabled: Включены ли уведомления в шапке.
        fallback_reason: Причина деградации исполнения либо `None`.
    """

    execution_mode: Callable[[], str]
    persistence_backend: Callable[[], str]
    storage_backend: Callable[[], str]
    proposals_backend: Callable[[], str]
    memory_flags: Callable[[], tuple[bool, bool, bool]]
    mcp_enabled: Callable[[], bool]
    notifications_enabled: Callable[[], bool] = lambda: False
    fallback_reason: Callable[[], str | None] | None = None

    def status(self) -> RuntimeStatus:
        """Вернуть снимок на момент вызова без кэширования."""
        memory_read, memory_write, memory_procedural = self.memory_flags()
        return RuntimeStatus(
            execution_mode=self.execution_mode(),
            persistence_backend=self.persistence_backend(),
            storage_backend=self.storage_backend(),
            proposals_backend=self.proposals_backend(),
            memory_read_enabled=memory_read,
            memory_write_enabled=memory_write,
            memory_procedural_enabled=memory_procedural,
            mcp_enabled=self.mcp_enabled(),
            notifications_enabled=self.notifications_enabled(),
            fallback_reason=self.fallback_reason() if self.fallback_reason is not None else None,
        )
