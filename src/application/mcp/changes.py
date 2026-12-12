"""Прикладная оркестрация изменений пользовательского MCP-каталога.

Любая правка серверов, инструментов или egress меняет набор tools, из которого
собирается граф пользователя. Сброс кэша рантайма и очистка сессионных ключей
принадлежат сценарию, а не UI: тот же сценарий должен работать из CLI или API.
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
        SetMCPEgressCommand,
        SetMCPServerEnabledCommand,
        SetMCPToolEnabledCommand,
    )
    from src.application.mcp.ports import MCPCredentialStorePort, UserMCPMutationPort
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
        credentials: MCPCredentialStorePort,
    ) -> None:
        """Собрать сценарий.

        Args:
            service: Каталог серверов и подтверждённых инструментов.
            runtime_cache: Кэш скомпилированных графов пользователя.
            credentials: Сессионные ключи MCP.
        """
        self._service = service
        self._runtime_cache = runtime_cache
        self._credentials = credentials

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
        """Изменить передачу профиля и сбросить графы пользователя."""
        view = await self._service.set_egress(command)
        self._runtime_cache.invalidate(command.user_id)
        return view

    async def delete_server(self, command: DeleteUserMCPServerCommand) -> None:
        """Удалить сервер, сбросить графы и очистить сессионные ключи."""
        await self._service.delete_server(command)
        try:
            self._runtime_cache.invalidate(command.user_id)
        finally:
            try:
                await self._credentials.clear_server(user_id=command.user_id, server_id=command.server_id)
            except Exception as exc:  # noqa: BLE001 - сервер уже удалён, ключи чистим best-effort
                _log.error(
                    'ключи удалённого MCP-сервера не очищены',
                    extra={
                        'user_id': command.user_id,
                        'server_id': command.server_id,
                        'error_type': type(exc).__name__,
                    },
                    exc_info=True,
                )
