"""In-memory реализация каталога пользовательских MCP-серверов (тесты)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.errors import NotFoundError, VersionConflictError
from src.domain.mcp import UserMCPServer, UserMCPServerStatus, UserMCPTool

if TYPE_CHECKING:
    from collections.abc import Sequence


class InMemoryUserMCPRepository:
    """Тот же контракт, что у PostgreSQL-адаптера, включая optimistic locking."""

    def __init__(self) -> None:
        """Инициализировать пустые хранилища."""
        self._servers: dict[str, UserMCPServer] = {}
        self._tools: dict[tuple[str, str], UserMCPTool] = {}
        self._lock = asyncio.Lock()

    async def list_servers(self, *, user_id: str) -> list[UserMCPServer]:
        """Серверы пользователя, свежие сверху."""
        return sorted(
            (server for server in self._servers.values() if server.user_id == user_id),
            key=lambda item: item.updated_at or datetime.min.replace(tzinfo=UTC),
            reverse=True,
        )

    async def get_server(self, *, user_id: str, server_id: str) -> UserMCPServer | None:
        """Сервер владельца либо `None`."""
        server = self._servers.get(server_id)
        return server if server is not None and server.user_id == user_id else None

    async def get_server_by_name(self, *, user_id: str, name: str) -> UserMCPServer | None:
        """Сервер по slug в рамках пользователя."""
        for server in self._servers.values():
            if server.user_id == user_id and server.name == name:
                return server
        return None

    async def create_server(self, server: UserMCPServer) -> UserMCPServer:
        """Создать сервер (имя уникально в рамках пользователя)."""
        async with self._lock:
            existing = await self.get_server_by_name(user_id=server.user_id, name=server.name)
            if existing is not None:
                raise VersionConflictError('Сервер с таким именем уже добавлен.')
            stored = replace(server, created_at=server.created_at or datetime.now(tz=UTC))
            self._servers[stored.server_id] = stored
            return stored

    async def update_server(self, server: UserMCPServer, *, expected_revision: int) -> UserMCPServer:
        """Обновить управляемые поля сервера, подняв ревизию.

        Меняются только `status`, `allow_data_egress` и `last_error`: `name`/`url`
        — идентичность записи, и PostgreSQL-адаптер их не обновляет. Применять
        входящий объект целиком значило бы разрешать операцию, которой нет в
        production.
        """
        async with self._lock:
            current = self._servers.get(server.server_id)
            if current is None or current.user_id != server.user_id:
                raise NotFoundError('MCP-сервер не найден.')
            if current.revision != expected_revision:
                raise VersionConflictError('MCP-сервер изменён: обновите страницу.')
            stored = replace(
                current,
                status=server.status,
                allow_data_egress=server.allow_data_egress,
                last_error=server.last_error,
                revision=current.revision + 1,
                updated_at=datetime.now(tz=UTC),
            )
            self._servers[server.server_id] = stored
            return stored

    async def delete_server(self, *, user_id: str, server_id: str) -> None:
        """Удалить сервер и его инструменты (идемпотентно)."""
        async with self._lock:
            server = self._servers.get(server_id)
            if server is None or server.user_id != user_id:
                return
            self._servers.pop(server_id, None)
            for key in [key for key in self._tools if key[0] == server_id]:
                self._tools.pop(key, None)

    async def list_tools(self, *, user_id: str, server_id: str) -> list[UserMCPTool]:
        """Инструменты сервера (в порядке обнаружения по имени)."""
        server = await self.get_server(user_id=user_id, server_id=server_id)
        if server is None:
            return []
        return sorted(
            (tool for (owner, _), tool in self._tools.items() if owner == server_id),
            key=lambda item: item.name,
        )

    async def list_tools_for_servers(self, *, user_id: str, server_ids: Sequence[str]) -> dict[str, list[UserMCPTool]]:
        """Каталоги серверов одним чтением; сервер без инструментов — пустой список."""
        catalogs: dict[str, list[UserMCPTool]] = {}
        for server_id in dict.fromkeys(server_ids):
            server = await self.get_server(user_id=user_id, server_id=server_id)
            if server is None:
                continue
            catalogs[server_id] = sorted(
                (tool for (owner, _), tool in self._tools.items() if owner == server_id),
                key=lambda item: item.name,
            )
        return catalogs

    async def replace_tools(
        self,
        *,
        user_id: str,
        server_id: str,
        tools: list[UserMCPTool],
    ) -> None:
        """Заменить каталог; подтверждение сохраняется только при том же `schema_hash`."""
        async with self._lock:
            server = self._servers.get(server_id)
            if server is None or server.user_id != user_id:
                raise NotFoundError('MCP-сервер не найден.')
            now = datetime.now(tz=UTC)
            previous = {tool.name: tool for (owner, _), tool in self._tools.items() if owner == server_id}
            for key in [key for key in self._tools if key[0] == server_id]:
                self._tools.pop(key, None)
            for tool in tools:
                old = previous.get(tool.name)
                enabled = bool(old.enabled and old.schema_hash == tool.schema_hash) if old is not None else False
                self._tools[(server_id, tool.name)] = replace(
                    tool,
                    user_id=user_id,
                    enabled=enabled,
                    discovered_at=now,
                )

    async def set_tool_enabled(
        self,
        *,
        user_id: str,
        server_id: str,
        tool_name: str,
        enabled: bool,
    ) -> UserMCPTool:
        """Подтвердить/отозвать инструмент."""
        async with self._lock:
            key = (server_id, tool_name)
            tool = self._tools.get(key)
            if tool is None or tool.user_id != user_id:
                raise NotFoundError('MCP-инструмент не найден.')
            server = self._servers.get(server_id)
            if server is None or server.user_id != user_id:
                raise NotFoundError('MCP-сервер не найден.')
            updated = replace(tool, enabled=enabled)
            self._tools[key] = updated
            self._servers[server_id] = replace(
                server,
                revision=server.revision + 1,
                updated_at=datetime.now(tz=UTC),
            )
            return updated

    async def list_exposed(self, *, user_id: str) -> list[tuple[UserMCPServer, UserMCPTool]]:
        """Активные серверы и подтверждённые инструменты."""
        servers = {
            server.server_id: server
            for server in self._servers.values()
            if server.user_id == user_id and server.status is UserMCPServerStatus.ACTIVE
        }
        pairs = [
            (servers[tool.server_id], tool)
            for tool in self._tools.values()
            if tool.user_id == user_id and tool.enabled and tool.server_id in servers
        ]
        return sorted(pairs, key=lambda item: (item[0].name, item[1].name))


__all__ = [
    'InMemoryUserMCPRepository',
]
