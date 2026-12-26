"""DTO пользовательских MCP-коннекторов.

Ключи серверов здесь отсутствуют намеренно: токен приходит в команде на один
вызов (discovery/refresh) и не попадает ни в представления, ни в БД.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = [
    'AddUserMCPServerCommand',
    'DeleteUserMCPServerCommand',
    'MCPServerView',
    'MCPToolView',
    'RefreshUserMCPToolsCommand',
    'SaveUserMCPTokenCommand',
    'SetMCPEgressCommand',
    'SetMCPServerEnabledCommand',
    'SetMCPToolEnabledCommand',
    'UserMCPServersQuery',
]


@dataclass(frozen=True, slots=True)
class MCPToolView:
    """Инструмент для UI: риск, состояние подтверждения и схема."""

    name: str
    description: str
    risk: str
    requires_approval: bool
    enabled: bool
    schema_text: str


@dataclass(frozen=True, slots=True)
class MCPServerView:
    """Сервер для UI без секретов; только факт и маска токена из Vault."""

    server_id: str
    name: str
    url: str
    status: str
    revision: int
    allow_data_egress: bool
    last_error: str
    tools: tuple[MCPToolView, ...]
    token_configured: bool = False
    token_hint: str = ''


@dataclass(frozen=True, slots=True)
class AddUserMCPServerCommand:
    """Добавить сервер: discovery выполняется сразу, инструменты ждут подтверждения.

    `token` — однократный ввод формы: он сразу сохраняется в Secret Vault и не
    возвращается в представления/состояние UI.
    """

    user_id: str
    name: str
    url: str
    token: str | None = None
    allow_data_egress: bool = False


@dataclass(frozen=True, slots=True)
class RefreshUserMCPToolsCommand:
    """Перечитать каталог инструментов сервера; токен берётся из Vault по владельцу."""

    user_id: str
    server_id: str


@dataclass(frozen=True, slots=True)
class SaveUserMCPTokenCommand:
    """Сохранить новый токен сервера в Secret Vault и обновить каталог."""

    user_id: str
    server_id: str
    token: str


@dataclass(frozen=True, slots=True)
class SetMCPToolEnabledCommand:
    """Подтвердить или отозвать отдельный инструмент."""

    user_id: str
    server_id: str
    tool_name: str
    enabled: bool


@dataclass(frozen=True, slots=True)
class SetMCPServerEnabledCommand:
    """Включить/выключить сервер целиком."""

    user_id: str
    server_id: str
    enabled: bool


@dataclass(frozen=True, slots=True)
class SetMCPEgressCommand:
    """Разрешить/запретить передачу пользовательских данных на сервер."""

    user_id: str
    server_id: str
    allow: bool


@dataclass(frozen=True, slots=True)
class DeleteUserMCPServerCommand:
    """Удалить сервер вместе с инструментами."""

    user_id: str
    server_id: str


@dataclass(frozen=True, slots=True)
class UserMCPServersQuery:
    """Список серверов пользователя."""

    user_id: str


#: Внутренний снимок инструмента для сборки агента (без UI-полей).
@dataclass(frozen=True, slots=True)
class ExposedMCPTool:
    """Разрешённый к показу модели инструмент вместе с сервером."""

    user_id: str
    server_id: str
    server_name: str
    server_revision: int
    url: str
    allow_data_egress: bool
    tool: Any
