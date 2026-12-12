"""Порты хранения и discovery пользовательских MCP-серверов.

Application-слой владеет политикой (подтверждение, риск, лимиты), адаптер —
атомарностью: ревизия сервера инкрементируется вместе с изменением каталога,
иначе кэш агента пользователя останется со старым toolset.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime

    from src.application.mcp.dto import (
        AddUserMCPServerCommand,
        DeleteUserMCPServerCommand,
        MCPServerView,
        RefreshUserMCPToolsCommand,
        SetMCPEgressCommand,
        SetMCPServerEnabledCommand,
        SetMCPToolEnabledCommand,
    )
    from src.domain.mcp import DiscoveredMCPTool, UserMCPServer, UserMCPTool

__all__ = [
    'MCPAuditPort',
    'MCPCredentialStorePort',
    'MCPDiscoveryPort',
    'MCPRunCredentialPort',
    'UserMCPMutationPort',
    'UserMCPRepositoryPort',
]


@runtime_checkable
class MCPDiscoveryPort(Protocol):
    """Discovery без хранения: URL и токен приходят на один вызов."""

    async def list_tools(self, *, url: str, token: str | None) -> list[DiscoveredMCPTool]:
        """Вернуть каталог инструментов сервера.

        Raises:
            Exception: Транспорт/авторизация недоступны (адаптер переводит в
                типизированную ошибку прикладного слоя).
        """
        ...


@runtime_checkable
class MCPAuditPort(Protocol):
    """Durable-аудит внешних действий MCP (без аргументов и результатов)."""

    async def record(
        self,
        *,
        user_id: str,
        server_id: str,
        tool_name: str,
        status: str,
        reason_code: str,
        args_digest: str,
        now: datetime,
    ) -> None:
        """Записать событие вызова; сбой аудита не должен ломать вызов."""
        ...


@runtime_checkable
class MCPRunCredentialPort(Protocol):
    """Сессионные ключи MCP на время запуска (только память процесса)."""

    async def load_run(self, *, user_id: str, run_id: str, secrets: Mapping[str, str]) -> None:
        """Положить ключи запуска в сессионное хранилище."""
        ...

    async def clear_run(self, *, user_id: str, run_id: str) -> None:
        """Удалить ключи запуска после терминального статуса."""
        ...

    async def clear_user(self, user_id: str) -> None:
        """Удалить ключи пользователя (logout/закрытие процесса)."""
        ...


@runtime_checkable
class MCPCredentialStorePort(Protocol):
    """Сессионные ключи MCP, привязанные к пользователю и серверу.

    Очистка вызывается прикладным сценарием, а не UI: удаление сервера и
    аккаунта должны убирать credential независимо от транспорта.
    """

    async def clear_server(self, *, user_id: str, server_id: str) -> None:
        """Удалить ключи сервера во всех запусках пользователя."""
        ...

    async def clear_user(self, user_id: str) -> None:
        """Удалить все ключи пользователя."""
        ...


@runtime_checkable
class UserMCPMutationPort(Protocol):
    """Мутации каталога, после которых меняется набор инструментов агента."""

    async def add_server(self, command: AddUserMCPServerCommand) -> MCPServerView:
        """Добавить сервер и вернуть его представление."""
        ...

    async def refresh_tools(self, command: RefreshUserMCPToolsCommand) -> MCPServerView:
        """Перечитать каталог инструментов сервера."""
        ...

    async def set_tool_enabled(self, command: SetMCPToolEnabledCommand) -> MCPServerView:
        """Подтвердить или отозвать инструмент."""
        ...

    async def set_server_enabled(self, command: SetMCPServerEnabledCommand) -> MCPServerView:
        """Включить или выключить сервер целиком."""
        ...

    async def set_egress(self, command: SetMCPEgressCommand) -> MCPServerView:
        """Изменить разрешение на передачу профиля."""
        ...

    async def delete_server(self, command: DeleteUserMCPServerCommand) -> None:
        """Удалить сервер вместе с инструментами."""
        ...


@runtime_checkable
class UserMCPRepositoryPort(Protocol):
    """Хранилище серверов и инструментов пользователя."""

    async def list_servers(self, *, user_id: str) -> list[UserMCPServer]:
        """Вернуть серверы пользователя (свежие сверху)."""
        ...

    async def get_server(self, *, user_id: str, server_id: str) -> UserMCPServer | None:
        """Вернуть сервер владельца либо `None`."""
        ...

    async def get_server_by_name(self, *, user_id: str, name: str) -> UserMCPServer | None:
        """Вернуть сервер по slug (уникален в рамках пользователя)."""
        ...

    async def create_server(self, server: UserMCPServer) -> UserMCPServer:
        """Создать сервер; дубликат имени — ошибка."""
        ...

    async def update_server(
        self,
        server: UserMCPServer,
        *,
        expected_revision: int,
    ) -> UserMCPServer:
        """Обновить управляемые поля сервера с optimistic locking и инкрементом ревизии.

        Меняются `status`, `allow_data_egress` и `last_error`; `name`/`url` —
        идентичность записи, через этот метод они не переписываются.
        """
        ...

    async def delete_server(self, *, user_id: str, server_id: str) -> None:
        """Удалить сервер и его инструменты."""
        ...

    async def list_tools(self, *, user_id: str, server_id: str) -> list[UserMCPTool]:
        """Вернуть инструменты сервера."""
        ...

    async def list_tools_for_servers(self, *, user_id: str, server_ids: Sequence[str]) -> dict[str, list[UserMCPTool]]:
        """Вернуть каталоги нескольких серверов одним запросом.

        Ключи — ровно те `server_ids`, которые существуют и принадлежат
        `user_id`; чужой и удалённый сервер в результат не попадают. Инструменты
        каждого сервера отсортированы по имени, как у `list_tools`, а сервер без
        инструментов получает пустой список.
        """
        ...

    async def replace_tools(
        self,
        *,
        user_id: str,
        server_id: str,
        tools: list[UserMCPTool],
    ) -> None:
        """Заменить каталог инструментов, сохранив подтверждение при том же хэше."""
        ...

    async def set_tool_enabled(
        self,
        *,
        user_id: str,
        server_id: str,
        tool_name: str,
        enabled: bool,
    ) -> UserMCPTool:
        """Подтвердить/отозвать инструмент; поднимает `NotFoundError`."""
        ...

    async def list_exposed(self, *, user_id: str) -> list[tuple[UserMCPServer, UserMCPTool]]:
        """Вернуть пары «активный сервер + подтверждённый инструмент»."""
        ...
