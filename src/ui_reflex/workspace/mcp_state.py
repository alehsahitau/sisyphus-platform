"""Состояние раздела «Подключения»: MCP-серверы, инструменты и токены сессии.

Токены живут только в backend-only поле `_mcp_tokens` и передаются worker'у
точечно на время запуска. Каталог нужен и чату: если экран «Подключения» его
не читал, `_enabled_secrets_for_run` догружает его, иначе нельзя отличить
включённый сервер от выключенного.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.application.identity.user_locale import DEFAULT_LOCALE
from src.bootstrap import get_app_container
from src.ui_reflex.workspace.sections.mcp import (
    add_server,
    delete_server,
    load_mcp,
    refresh_tools,
    save_token,
    set_egress,
    set_server_enabled,
    toggle_tool,
)
from src.ui_reflex.workspace.support import ensure_principal

__all__ = ['McpState']


class McpState(rx.State):
    """MCP-подключения владельца: только JSON-примитивы в публичных полях."""

    #: Язык интерфейса из подтверждённой сессии — зеркало для read-моделей.
    locale: str = DEFAULT_LOCALE
    mcp_servers: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    mcp_tools: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    mcp_notice: str = ''
    mcp_notice_kind: str = 'info'
    mcp_enabled: bool = False
    #: Ключи MCP-серверов в памяти процесса сессии. Приватное поле: Reflex не
    #: синхронизирует его с браузером, поэтому токен не уходит на фронтенд.
    _mcp_tokens: dict[str, str] = {}  # noqa: RUF012 - class-level state Reflex
    #: Каталог MCP уже прочитан: resume не перечитывает его на каждый вызов.
    _mcp_catalog_loaded: bool = False

    @rx.var
    def has_mcp_servers(self) -> bool:
        """Есть ли подключённые серверы."""
        return bool(self.mcp_servers)

    @rx.var
    def has_mcp_tools(self) -> bool:
        """Есть ли инструменты у серверов."""
        return bool(self.mcp_tools)

    async def load_section_data(self, container: Any, *, user_id: str, keep_notice: bool = False) -> None:
        """Plain-метод для оркестратора `_load_section('mcp')`."""
        await load_mcp(self, container, user_id=user_id, keep_notice=keep_notice)
        self._mcp_catalog_loaded = True

    async def _enabled_secrets_for_run(self, container: Any, *, user_id: str) -> dict[str, str]:
        """Токены активных серверов с включёнными инструментами.

        Общий контракт для workspace-resume и чата: каталог догружается, если
        экран его не читал.
        """
        await self._ensure_catalog(container, user_id=user_id)
        return self._enabled_secrets()

    def reset_content(self) -> None:
        """Убрать серверы и токены при смене/утрате principal."""
        self.locale = DEFAULT_LOCALE
        self.mcp_servers = []
        self.mcp_tools = []
        self.mcp_notice = ''
        self.mcp_notice_kind = 'info'
        self.mcp_enabled = False
        self._mcp_catalog_loaded = False
        self._mcp_tokens = {}

    def clear_notice(self) -> None:
        """Уход из раздела не показывает прошлое сообщение как состояние."""
        self.mcp_notice = ''
        self.mcp_notice_kind = 'info'

    @rx.event
    async def add_mcp_server(self, form_data: dict[str, str] | None = None) -> None:
        """Добавить сервер: URL, ключ и сразу discovery."""
        await self._apply(add_server, form_data=form_data)

    @rx.event
    async def save_mcp_token(self, form_data: dict[str, str] | None = None) -> None:
        """Сохранить ключ в памяти сессии и обновить каталог сервера."""
        await self._apply(save_token, form_data=form_data)

    @rx.event
    async def refresh_mcp_tools(self, server_id: str) -> None:
        """Обновить каталог сервера ключом из сессии."""
        await self._apply(refresh_tools, server_id=server_id)

    @rx.event
    async def toggle_mcp_tool(self, server_id: str, tool_name: str, enabled: str) -> None:
        """Подтвердить или отозвать инструмент."""
        await self._apply(toggle_tool, server_id=server_id, tool_name=tool_name, enabled=enabled)

    @rx.event
    async def set_mcp_server_enabled(self, server_id: str, enabled: bool) -> None:
        """Включить или выключить сервер целиком (явное булево состояние)."""
        await self._apply(set_server_enabled, server_id=server_id, enabled=enabled)

    @rx.event
    async def set_mcp_egress(self, server_id: str, allow: bool) -> None:
        """Разрешить или запретить передачу данных пользователя во внешний инструмент."""
        await self._apply(set_egress, server_id=server_id, allow=allow)

    @rx.event
    async def delete_mcp_server(self, server_id: str) -> None:
        """Удалить сервер и его инструменты."""
        await self._apply(delete_server, server_id=server_id)

    async def _apply(self, operation: Any, **kwargs: Any) -> None:
        """Выполнить действие над сервером и перечитать каталог с его сообщением."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        container = get_app_container()
        await operation(
            self,
            container,
            user_id=user_id,
            reload=self._reload(container, user_id),
            **kwargs,
        )

    async def _ensure_catalog(self, container: Any, *, user_id: str) -> None:
        """Догрузить каталог MCP, если resume пришёл с экрана без этого раздела."""
        if not self.mcp_enabled or self._mcp_catalog_loaded or self.mcp_servers or self.mcp_tools:
            return
        if getattr(container, 'user_mcp_service', None) is None:
            return
        await load_mcp(self, container, user_id=user_id, keep_notice=True)
        self._mcp_catalog_loaded = True

    def _enabled_secrets(self) -> dict[str, str]:
        """Токены активных серверов, у которых включён хотя бы один инструмент."""
        active_servers = {str(row.get('server_id') or '') for row in self.mcp_servers if row.get('status') == 'active'}
        tool_servers = {str(row.get('server_id') or '') for row in self.mcp_tools if row.get('enabled') == '1'}
        needed = active_servers & tool_servers
        return {server_id: token for server_id, token in self._mcp_tokens.items() if token and server_id in needed}

    def _reload(self, container: Any, user_id: str) -> Any:
        """Перечитать каталог, сохранив сообщение о только что выполненном действии."""

        async def _run() -> None:
            await self.load_section_data(container, user_id=user_id, keep_notice=True)

        return _run
