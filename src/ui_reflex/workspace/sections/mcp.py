"""Read-модель и мутации раздела «Подключения» без импорта Reflex-состояния."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from src.application.mcp.dto import (
    AddUserMCPServerCommand,
    DeleteUserMCPServerCommand,
    RefreshUserMCPToolsCommand,
    SetMCPEgressCommand,
    SetMCPServerEnabledCommand,
    SetMCPToolEnabledCommand,
    UserMCPServersQuery,
)
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, KEYS, resolve
from src.ui_reflex.i18n.errors import error_key, translate_error
from src.ui_reflex.projection import mcp_server_view, mcp_tool_view
from src.ui_reflex.workspace.sections._common import locale_of, set_section_notice
from src.ui_reflex.workspace.sections.notices import settle_load_notice

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from src.bootstrap import AppContainer

__all__ = [
    'McpStateView',
    'McpView',
    'add_server',
    'delete_server',
    'load_mcp',
    'refresh_tools',
    'save_token',
    'set_egress',
    'set_server_enabled',
    'toggle_tool',
]

_log = get_logger(__name__)


class McpView(Protocol):
    """Поля раздела MCP, которые обновляет загрузка."""

    mcp_servers: list[dict[str, str]]
    mcp_tools: list[dict[str, str]]
    mcp_notice: str
    mcp_notice_kind: str
    mcp_enabled: bool
    locale: str


class McpStateView(McpView, Protocol):
    """Дополнительные приватные поля, нужные мутациям."""

    _mcp_tokens: dict[str, str]


async def load_mcp(
    view: McpView,
    container: AppContainer,
    *,
    user_id: str,
    keep_notice: bool = False,
) -> None:
    """Прочитать серверы и инструменты владельца без секретов.

    `keep_notice` — перечитывание по следам действия: его сообщение остаётся
    на экране, а обычная загрузка раздела сообщение очищает.

    Сбой каталога не ломает workspace: раздел показывает причину и пустой
    список, остальные панели остаются доступными.
    """
    service = container.user_mcp_service
    try:
        servers = await service.list_servers(UserMCPServersQuery(user_id=user_id))
    except Exception as exc:  # noqa: BLE001 - MCP не должен ломать workspace
        _log.warning(
            'workspace: MCP-серверы не прочитаны',
            extra={'user_id': user_id, 'action': 'load_mcp', 'error_type': type(exc).__name__},
        )
        view.mcp_servers = []
        view.mcp_tools = []
        set_section_notice(view, 'mcp', resolve('workspace.mcp.notice_load_failed', locale_of(view)), 'error')
        return
    locale = locale_of(view)
    view.mcp_servers = [mcp_server_view(item, locale=locale) for item in servers]
    view.mcp_tools = [
        mcp_tool_view(server.server_id, tool, locale=locale) for server in servers for tool in server.tools
    ]
    # Пустота каталога — состояние списка: её показывает пустая карточка раздела.
    explanation = '' if view.mcp_enabled else resolve('workspace.mcp.notice_disabled', locale)
    settle_load_notice(
        lambda text: set_section_notice(view, 'mcp', text),
        explanation=explanation,
        keep_notice=keep_notice,
        current_notice=view.mcp_notice,
    )


def _mcp_error(exc: Exception, locale: str = DEFAULT_LOCALE) -> str:
    """Безопасное сообщение об ошибке MCP для UI (без URL и токена)."""
    code = str(getattr(exc, 'code', '') or '')
    if code and error_key(code) in KEYS:
        return translate_error(code, locale)
    return resolve('workspace.mcp.notice_action_failed', locale)


async def _apply(
    view: McpStateView,
    mutate: Callable[[], Awaitable[object]],
    *,
    user_id: str,
    action: str,
    success: str,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Выполнить мутацию, показать исход и перечитать раздел.

    Отказ не скрывается: пользователь видит безопасное сообщение, а каталог
    перечитывается, чтобы не остался устаревший список.
    """
    try:
        await mutate()
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: MCP-операция не выполнена',
            extra={'user_id': user_id, 'action': action, 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'mcp', _mcp_error(exc, locale_of(view)), 'error')
    else:
        set_section_notice(view, 'mcp', success, 'success')
    await reload()


async def add_server(
    view: McpStateView,
    container: AppContainer,
    *,
    user_id: str,
    form_data: dict[str, str] | None,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Добавить сервер, запомнить ключ в сессии и перечитать каталог."""
    data = form_data or {}
    token = str(data.get('token') or '').strip()
    try:
        server = await container.user_mcp_change_service.add_server(
            AddUserMCPServerCommand(
                user_id=user_id,
                name=str(data.get('name') or '').strip(),
                url=str(data.get('url') or '').strip(),
                token=token or None,
            )
        )
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: MCP-операция не выполнена',
            extra={'user_id': user_id, 'action': 'add_server', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'mcp', _mcp_error(exc, locale_of(view)), 'error')
    else:
        if token:
            view._mcp_tokens = {**view._mcp_tokens, server.server_id: token}
        set_section_notice(view, 'mcp', resolve('workspace.mcp.notice_added', locale_of(view)), 'success')
    await reload()


async def save_token(
    view: McpStateView,
    container: AppContainer,
    *,
    user_id: str,
    form_data: dict[str, str] | None,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Сохранить ключ в приватном состоянии сессии и обновить каталог."""
    data = form_data or {}
    server_id = str(data.get('server_id') or '')
    token = str(data.get('token') or '').strip()
    if not server_id or not token:
        set_section_notice(view, 'mcp', resolve('workspace.mcp.notice_key_required', locale_of(view)), 'error')
        return
    view._mcp_tokens = {**view._mcp_tokens, server_id: token}
    await _apply(
        view,
        lambda: container.user_mcp_change_service.refresh_tools(
            RefreshUserMCPToolsCommand(user_id=user_id, server_id=server_id, token=token)
        ),
        user_id=user_id,
        action='save_token',
        success=resolve('workspace.mcp.notice_catalog_updated_pending', locale_of(view)),
        reload=reload,
    )


async def refresh_tools(
    view: McpStateView,
    container: AppContainer,
    *,
    user_id: str,
    server_id: str,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Обновить каталог сервера ключом из приватного состояния сессии."""
    token = view._mcp_tokens.get(server_id, '')
    if not token:
        set_section_notice(view, 'mcp', resolve('workspace.mcp.notice_key_missing', locale_of(view)))
        return
    await _apply(
        view,
        lambda: container.user_mcp_change_service.refresh_tools(
            RefreshUserMCPToolsCommand(user_id=user_id, server_id=server_id, token=token)
        ),
        user_id=user_id,
        action='refresh_tools',
        success=resolve('workspace.mcp.notice_catalog_updated', locale_of(view)),
        reload=reload,
    )


async def toggle_tool(
    view: McpStateView,
    container: AppContainer,
    *,
    user_id: str,
    server_id: str,
    tool_name: str,
    enabled: str,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Подтвердить или отозвать инструмент."""
    await _apply(
        view,
        lambda: container.user_mcp_change_service.set_tool_enabled(
            SetMCPToolEnabledCommand(
                user_id=user_id,
                server_id=server_id,
                tool_name=tool_name,
                enabled=str(enabled) != '1',
            )
        ),
        user_id=user_id,
        action='toggle_tool',
        success=resolve('workspace.mcp.notice_tool_updated', locale_of(view)),
        reload=reload,
    )


async def set_server_enabled(
    view: McpStateView,
    container: AppContainer,
    *,
    user_id: str,
    server_id: str,
    enabled: bool,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Включить или выключить сервер целиком."""
    await _apply(
        view,
        lambda: container.user_mcp_change_service.set_server_enabled(
            SetMCPServerEnabledCommand(user_id=user_id, server_id=server_id, enabled=bool(enabled))
        ),
        user_id=user_id,
        action='set_server_enabled',
        success=resolve('workspace.mcp.notice_server_updated', locale_of(view)),
        reload=reload,
    )


async def set_egress(
    view: McpStateView,
    container: AppContainer,
    *,
    user_id: str,
    server_id: str,
    allow: bool,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Изменить разрешение на передачу данных во внешний инструмент."""
    await _apply(
        view,
        lambda: container.user_mcp_change_service.set_egress(
            SetMCPEgressCommand(user_id=user_id, server_id=server_id, allow=bool(allow))
        ),
        user_id=user_id,
        action='set_egress',
        success=resolve('workspace.mcp.notice_egress_updated', locale_of(view)),
        reload=reload,
    )


async def delete_server(
    view: McpStateView,
    container: AppContainer,
    *,
    user_id: str,
    server_id: str,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Удалить сервер и убрать его ключ из приватного состояния сессии."""
    try:
        await container.user_mcp_change_service.delete_server(
            DeleteUserMCPServerCommand(user_id=user_id, server_id=server_id)
        )
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'workspace: MCP-операция не выполнена',
            extra={'user_id': user_id, 'action': 'delete_server', 'error_type': type(exc).__name__},
            exc_info=True,
        )
        set_section_notice(view, 'mcp', _mcp_error(exc, locale_of(view)), 'error')
    else:
        tokens = dict(view._mcp_tokens)
        tokens.pop(server_id, None)
        view._mcp_tokens = tokens
        set_section_notice(view, 'mcp', resolve('workspace.mcp.notice_deleted', locale_of(view)), 'success')
    await reload()
