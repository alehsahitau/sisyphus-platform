"""Прикладная оркестрация изменений пользовательского MCP-каталога.

Любая правка серверов, инструментов или egress меняет набор tools, из которого
собирается граф пользователя. Сброс кэша рантайма принадлежит сценарию, а не
UI: тот же сценарий должен работать из CLI или API. Токены серверов живут в
Secret Vault и отзываются самим каталогом при удалении/ошибке.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.application.mcp.dto import (
        AddUserMCPServerCommand,
        DeleteUserMCPServerCommand,
        MCPServerView,
        RefreshUserMCPToolsCommand,
        SaveUserMCPTokenCommand,
        SetMCPEgressCommand,
        SetMCPServerEnabledCommand,
        SetMCPToolEnabledCommand,
    )
    from src.application.mcp.ports import UserMCPMutationPort
    from src.application.shared.ports import AgentRuntimeCachePort

__all__ = ['UserMCPChangeService']

_log = logging.getLogger(__name__)


class UserMCPChangeService:
    """Изменить каталог MCP и синхронизировать состояние рантайма.

    Кэш графов сбрасывается только после успешной мутации: отказ discovery или
    проверки владельца не должен сбрасывать рабочий набор инструментов.
    """

    def __init__(
        self,
        *,
        service: UserMCPMutationPort,
        runtime_cache: AgentRuntimeCachePort,
    ) -> None:
        """Собрать сценарий.

        Args:
            service: Каталог серверов и подтверждённых инструментов.
            runtime_cache: Кэш скомпилированных графов пользователя.
        """
        self._service = service
        self._runtime_cache = runtime_cache

    async def add_server(self, command: AddUserMCPServerCommand) -> MCPServerView:
        """Добавить сервер и сбросить графы пользователя.

        Raises:
            InvalidCommandError: Команда или лимит каталога некорректны.
            MCPUnavailableError: Discovery не получил каталог инструментов.
        """
        view = await self._service.add_server(command)
        self._runtime_cache.invalidate(command.user_id)
        return view

    async def refresh_tools(self, command: RefreshUserMCPToolsCommand) -> MCPServerView:
        """Перечитать каталог инструментов и сбросить графы пользователя.

        Raises:
            NotFoundError: Сервер не принадлежит пользователю.
            MCPUnavailableError: Сервер не ответил.
        """
        view = await self._service.refresh_tools(command)
        self._runtime_cache.invalidate(command.user_id)
        return view

    async def save_token(self, command: SaveUserMCPTokenCommand) -> MCPServerView:
        """Сохранить токен сервера в Vault, обновить каталог и сбросить графы."""
        view = await self._service.save_token(command)
        self._runtime_cache.invalidate(command.user_id)
        return view

    async def set_tool_enabled(self, command: SetMCPToolEnabledCommand) -> MCPServerView:
        """Подтвердить или отозвать инструмент и сбросить графы пользователя."""
        view = await self._service.set_tool_enabled(command)
        self._runtime_cache.invalidate(command.user_id)
        return view

    async def set_server_enabled(self, command: SetMCPServerEnabledCommand) -> MCPServerView:
        """Включить или выключить сервер и сбросить графы пользователя."""
        view = await self._service.set_server_enabled(command)
        self._runtime_cache.invalidate(command.user_id)
        return view

    async def set_egress(self, command: SetMCPEgressCommand) -> MCPServerView:
        """Изменить передачу пользовательских данных и сбросить графы пользователя."""
        view = await self._service.set_egress(command)
        self._runtime_cache.invalidate(command.user_id)
        return view

    async def delete_server(self, command: DeleteUserMCPServerCommand) -> None:
        """Удалить сервер (вместе с отзывом токена в Vault) и сбросить графы."""
        await self._service.delete_server(command)
        self._runtime_cache.invalidate(command.user_id)
