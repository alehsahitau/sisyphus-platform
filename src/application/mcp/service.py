"""Сценарии пользовательских MCP-коннекторов.

Границы:
    * ключ сервера приходит только в команде и никогда не пишется в БД/логи;
    * сервер и инструмент проверяются на владельца (иначе `NotFoundError`);
    * discovery выполняется до сохранения — пользователь сразу видит, что сервер
      ответил, а не «добавлено, но не работает»;
    * ревизия/`schema_hash` — основа инвалидации кэша агента и защиты от подмены
      инструмента между подтверждением и вызовом.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from src.application.errors import InvalidCommandError, MCPUnavailableError, NotFoundError
from src.application.mcp.dto import (
    AddUserMCPServerCommand,
    DeleteUserMCPServerCommand,
    ExposedMCPTool,
    MCPServerView,
    MCPToolView,
    RefreshUserMCPToolsCommand,
    SetMCPEgressCommand,
    SetMCPServerEnabledCommand,
    SetMCPToolEnabledCommand,
    UserMCPServersQuery,
)
from src.domain.mcp import (
    MCPToolRisk,
    UserMCPServer,
    UserMCPServerStatus,
    UserMCPTool,
    canonical_schema_hash,
    classify_tool_risk,
    normalize_server_name,
    validate_server_url,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.mcp.ports import MCPDiscoveryPort, UserMCPRepositoryPort

__all__ = ['UserMCPPolicy', 'UserMCPService']

_log = logging.getLogger(__name__)

#: Максимум символов JSON Schema в представлении для UI.
_MAX_SCHEMA_TEXT = 4000

#: Безопасное сообщение об ошибке discovery (без URL, токена и текста SDK).
_DISCOVERY_ERROR = 'MCP-сервер недоступен: проверьте URL и ключ доступа.'

#: Короткий TTL снимка каталога: отзыв между процессами вступает в силу не позже
#: этого окна, а горячий путь запуска и вызовов инструментов не читает join каждый раз.
_CATALOG_CACHE_TTL_SEC = 5.0


@dataclass(frozen=True, slots=True)
class _ExposedCacheEntry:
    """Снимок разрешённых инструментов пользователя на время TTL."""

    tools: tuple[ExposedMCPTool, ...]
    keys: frozenset[tuple[str, str]]
    expires_at: float


def _require_user(user_id: str) -> None:
    """Отказать, если владелец MCP-каталога не указан."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь MCP.')


@dataclass(frozen=True, slots=True)
class UserMCPPolicy:
    """Флаги и лимиты пользовательских коннекторов."""

    enabled: bool = False
    max_servers_per_user: int = 5
    max_tools_per_server: int = 40


class UserMCPService:
    """Каталог серверов, подтверждение инструментов и снимок для запуска."""

    def __init__(
        self,
        *,
        repository: UserMCPRepositoryPort,
        discovery: MCPDiscoveryPort,
        policy: UserMCPPolicy | None = None,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
        catalog_cache_ttl_sec: float = _CATALOG_CACHE_TTL_SEC,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        """Собрать сервис.

        Args:
            repository: Хранилище серверов/инструментов.
            discovery: Discovery без хранения секретов.
            policy: Флаги и лимиты.
            clock: Источник времени.
            id_factory: Генератор идентификаторов.
            catalog_cache_ttl_sec: TTL снимка каталога; `0` отключает кэш.
            monotonic: Часы для TTL (тесты).
        """
        self._repository = repository
        self._discovery = discovery
        self._policy = policy or UserMCPPolicy()
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: uuid4().hex)
        self._catalog_cache_ttl_sec = max(0.0, float(catalog_cache_ttl_sec))
        self._monotonic = monotonic or time.monotonic
        self._exposed_cache: dict[str, _ExposedCacheEntry] = {}

    @property
    def policy(self) -> UserMCPPolicy:
        """Вернуть действующую политику."""
        return self._policy

    async def list_servers(self, query: UserMCPServersQuery) -> list[MCPServerView]:
        """Вернуть серверы пользователя с инструментами (без секретов)."""
        _require_user(query.user_id)
        servers = await self._repository.list_servers(user_id=query.user_id)
        if not servers:
            return []
        catalogs = await self._repository.list_tools_for_servers(
            user_id=query.user_id,
            server_ids=[server.server_id for server in servers],
        )
        return [_server_view(server, catalogs.get(server.server_id, [])) for server in servers]

    async def add_server(self, command: AddUserMCPServerCommand) -> MCPServerView:
        """Проверить URL, выполнить discovery и сохранить сервер.

        Raises:
            InvalidCommandError: Флаг выключен, имя/URL некорректны или лимит.
            MCPUnavailableError: Сервер не ответил.
        """
        self._require_enabled()
        _require_user(command.user_id)
        try:
            name = normalize_server_name(command.name)
            url = validate_server_url(command.url)
        except ValueError as exc:
            raise InvalidCommandError(str(exc)) from exc
        existing = await self._repository.get_server_by_name(user_id=command.user_id, name=name)
        if existing is not None:
            raise InvalidCommandError('Сервер с таким именем уже добавлен.')
        servers = await self._repository.list_servers(user_id=command.user_id)
        if len(servers) >= self._policy.max_servers_per_user:
            raise InvalidCommandError(f'Достигнут лимит серверов: {self._policy.max_servers_per_user}.')
        discovered = await self._discover(url=url, token=command.token)
        now = self._clock()
        server = UserMCPServer(
            server_id=str(uuid4()),
            user_id=command.user_id,
            name=name,
            url=url,
            status=UserMCPServerStatus.ACTIVE,
            revision=1,
            allow_data_egress=command.allow_data_egress,
            created_at=now,
            updated_at=now,
        )
        stored = await self._repository.create_server(server)
        tools = _tools_from_discovery(user_id=command.user_id, server_id=stored.server_id, discovered=discovered)
        await self._repository.replace_tools(user_id=command.user_id, server_id=stored.server_id, tools=tools)
        self.invalidate(command.user_id)
        _log.info(
            'MCP-сервер добавлен',
            extra={'server_id': stored.server_id, 'count': len(tools), 'user_id': command.user_id},
        )
        return _server_view(stored, tools)

    async def refresh_tools(self, command: RefreshUserMCPToolsCommand) -> MCPServerView:
        """Перечитать каталог; новые инструменты ждут подтверждения.

        Raises:
            NotFoundError: Сервер не принадлежит пользователю.
            MCPUnavailableError: Сервер не ответил (статус помечается `error`).
        """
        self._require_enabled()
        _require_user(command.user_id)
        server = await self._require_server(user_id=command.user_id, server_id=command.server_id)
        try:
            discovered = await self._discover(url=server.url, token=command.token)
        except MCPUnavailableError as exc:
            await self._mark_error(server, exc.message)
            self.invalidate(command.user_id)
            raise
        tools = _tools_from_discovery(user_id=command.user_id, server_id=server.server_id, discovered=discovered)
        await self._repository.replace_tools(user_id=command.user_id, server_id=server.server_id, tools=tools)
        self.invalidate(command.user_id)
        updated = await self._repository.update_server(
            replace(server, status=UserMCPServerStatus.ACTIVE, last_error=None),
            expected_revision=server.revision,
        )
        stored = await self._repository.list_tools(user_id=command.user_id, server_id=server.server_id)
        return _server_view(updated, stored)

    async def set_tool_enabled(self, command: SetMCPToolEnabledCommand) -> MCPServerView:
        """Подтвердить/отозвать инструмент и вернуть обновлённый сервер."""
        self._require_enabled()
        _require_user(command.user_id)
        server = await self._require_server(user_id=command.user_id, server_id=command.server_id)
        await self._repository.set_tool_enabled(
            user_id=command.user_id,
            server_id=command.server_id,
            tool_name=command.tool_name,
            enabled=command.enabled,
        )
        self.invalidate(command.user_id)
        _log.info(
            'MCP-инструмент подтверждён или отозван',
            extra={
                'user_id': command.user_id,
                'server_id': command.server_id,
                'tool_name': command.tool_name,
                'enabled': command.enabled,
            },
        )
        current = await self._require_server(user_id=command.user_id, server_id=server.server_id)
        tools = await self._repository.list_tools(user_id=command.user_id, server_id=server.server_id)
        return _server_view(current, tools)

    async def set_server_enabled(self, command: SetMCPServerEnabledCommand) -> MCPServerView:
        """Включить/выключить сервер целиком."""
        self._require_enabled()
        _require_user(command.user_id)
        server = await self._require_server(user_id=command.user_id, server_id=command.server_id)
        status = UserMCPServerStatus.ACTIVE if command.enabled else UserMCPServerStatus.DISABLED
        updated = await self._repository.update_server(
            replace(server, status=status, last_error=None if command.enabled else server.last_error),
            expected_revision=server.revision,
        )
        self.invalidate(command.user_id)
        _log.info(
            'MCP-сервер включён или выключен',
            extra={'user_id': command.user_id, 'server_id': command.server_id, 'enabled': command.enabled},
        )
        tools = await self._repository.list_tools(user_id=command.user_id, server_id=server.server_id)
        return _server_view(updated, tools)

    async def set_egress(self, command: SetMCPEgressCommand) -> MCPServerView:
        """Разрешить/запретить передачу пользовательских данных на сервер."""
        self._require_enabled()
        _require_user(command.user_id)
        server = await self._require_server(user_id=command.user_id, server_id=command.server_id)
        updated = await self._repository.update_server(
            replace(server, allow_data_egress=command.allow),
            expected_revision=server.revision,
        )
        self.invalidate(command.user_id)
        _log.info(
            'изменён egress данных на MCP-сервер',
            extra={'user_id': command.user_id, 'server_id': command.server_id, 'allow': command.allow},
        )
        tools = await self._repository.list_tools(user_id=command.user_id, server_id=server.server_id)
        return _server_view(updated, tools)

    async def delete_server(self, command: DeleteUserMCPServerCommand) -> None:
        """Удалить сервер вместе с инструментами (идемпотентно)."""
        self._require_enabled()
        _require_user(command.user_id)
        await self._repository.delete_server(user_id=command.user_id, server_id=command.server_id)
        self.invalidate(command.user_id)
        _log.info(
            'MCP-сервер удалён',
            extra={'user_id': command.user_id, 'server_id': command.server_id},
        )

    async def exposed_tools(self, user_id: str) -> list[ExposedMCPTool]:
        """Снимок разрешённых инструментов для сборки агента пользователя."""
        _require_user(user_id)
        if not self._policy.enabled:
            return []
        entry = await self._exposed_snapshot(user_id)
        return list(entry.tools)

    async def tool_allowed(self, user_id: str, server_id: str, tool_name: str) -> bool:
        """Проверить перед вызовом: сервер активен, а инструмент подтверждён.

        Вызывается на каждом обращении: отзыв прав посреди run не должен
        исполняться из уже собранного графа. Снимок короткоживущий; локальная
        мутация каталога сбрасывает его сразу, другой процесс — по TTL.
        """
        _require_user(user_id)
        if not self._policy.enabled:
            return False
        entry = await self._exposed_snapshot(user_id)
        return (server_id, tool_name) in entry.keys

    async def _exposed_snapshot(self, user_id: str) -> _ExposedCacheEntry:
        """Вернуть снимок каталога из TTL-кэша или перечитать его.

        Истёкшая запись удаляется до чтения: сбой чтения не должен оставлять
        старый снимок доступным как свежий.
        """
        now = self._monotonic()
        cached = self._exposed_cache.get(user_id)
        if cached is not None and cached.expires_at > now:
            return cached
        self._exposed_cache.pop(user_id, None)
        pairs = await self._repository.list_exposed(user_id=user_id)
        exposed = [
            ExposedMCPTool(
                user_id=user_id,
                server_id=server.server_id,
                server_name=server.name,
                server_revision=server.revision,
                url=server.url,
                allow_data_egress=server.allow_data_egress,
                tool=tool,
            )
            for server, tool in pairs
        ]
        entry = _ExposedCacheEntry(
            tools=tuple(exposed),
            keys=frozenset((item.server_id, str(item.tool.name)) for item in exposed),
            expires_at=now + self._catalog_cache_ttl_sec,
        )
        if self._catalog_cache_ttl_sec > 0:
            self._exposed_cache[user_id] = entry
        return entry

    def invalidate(self, user_id: str) -> None:
        """Сбросить закэшированный снимок каталога пользователя."""
        self._exposed_cache.pop(user_id, None)

    def clear_cache(self) -> None:
        """Очистить кэш снимков каталога (остановка/тесты)."""
        self._exposed_cache.clear()

    @staticmethod
    def revision_for(exposed: list[ExposedMCPTool]) -> str:
        """Ключ версии по тому же снимку, из которого собирается агент.

        Ревизия и набор инструментов должны быть согласованы: отдельный запрос
        мог бы увидеть уже изменённый каталог и привязать кэш к чужой версии.
        """
        payload = '|'.join(
            f'{item.server_id}:{item.server_revision}:{item.server_name}:{item.tool.name}:{item.tool.schema_hash}'
            for item in exposed
        )
        return sha256(payload.encode('utf-8')).hexdigest()[:16]

    async def _discover(self, *, url: str, token: str | None) -> list[Any]:
        """Выполнить discovery, переводя любой сбой в типизированную ошибку."""
        try:
            discovered = await self._discovery.list_tools(url=url, token=token)
        except Exception as exc:
            _log.warning(
                'discovery пользовательского MCP не удался',
                extra={'error_type': type(exc).__name__},
            )
            raise MCPUnavailableError(_DISCOVERY_ERROR) from exc
        if len(discovered) > self._policy.max_tools_per_server:
            raise InvalidCommandError(
                f'Сервер объявляет слишком много инструментов (максимум {self._policy.max_tools_per_server}).'
            )
        return list(discovered)

    async def _require_server(self, *, user_id: str, server_id: str) -> UserMCPServer:
        """Вернуть сервер владельца или поднять `NotFoundError`."""
        server = await self._repository.get_server(user_id=user_id, server_id=server_id)
        if server is None:
            _log.warning(
                'отказ доступа к MCP-серверу: не найден или чужой',
                extra={'user_id': user_id, 'server_id': server_id},
            )
            raise NotFoundError('MCP-сервер не найден.')
        return server

    async def _mark_error(self, server: UserMCPServer, message: str) -> None:
        """Пометить сервер как `error`, не роняя исходную ошибку."""
        try:
            await self._repository.update_server(
                replace(server, status=UserMCPServerStatus.ERROR, last_error=message),
                expected_revision=server.revision,
            )
        except Exception as exc:  # noqa: BLE001 - диагностика не должна подменять ошибку discovery
            _log.warning(
                'не удалось пометить MCP-сервер ошибочным',
                extra={'server_id': server.server_id, 'error_type': type(exc).__name__},
            )

    def _require_enabled(self) -> None:
        """Проверить флаг пользовательских коннекторов."""
        if not self._policy.enabled:
            raise InvalidCommandError('Пользовательские MCP-коннекторы выключены настройкой установки.')


def _tools_from_discovery(
    *,
    user_id: str,
    server_id: str,
    discovered: list[Any],
) -> list[UserMCPTool]:
    """Преобразовать discovery в доменные инструменты (все ждут подтверждения)."""
    tools: list[UserMCPTool] = []
    for item in discovered:
        schema = dict(getattr(item, 'input_schema', {}) or {})
        name = str(getattr(item, 'name', '') or '').strip()
        if not name:
            continue
        description = str(getattr(item, 'description', '') or '')
        tools.append(
            UserMCPTool(
                server_id=server_id,
                user_id=user_id,
                name=name,
                description=description,
                input_schema=schema,
                schema_hash=canonical_schema_hash(schema),
                risk=classify_tool_risk(name, description),
                enabled=False,
            )
        )
    return tools


def _tool_view(tool: UserMCPTool) -> MCPToolView:
    """Представление инструмента для UI."""
    schema_text = json.dumps(tool.input_schema, ensure_ascii=False, indent=2, sort_keys=True)
    if len(schema_text) > _MAX_SCHEMA_TEXT:
        schema_text = schema_text[:_MAX_SCHEMA_TEXT] + '\n…'
    return MCPToolView(
        name=tool.name,
        description=tool.description,
        risk=tool.risk.value,
        requires_approval=tool.risk in {MCPToolRisk.WRITE, MCPToolRisk.DESTRUCTIVE},
        enabled=tool.enabled,
        schema_text=schema_text,
    )


def _server_view(server: UserMCPServer, tools: list[UserMCPTool]) -> MCPServerView:
    """Представление сервера для UI."""
    return MCPServerView(
        server_id=server.server_id,
        name=server.name,
        url=server.url,
        status=server.status.value,
        revision=server.revision,
        allow_data_egress=server.allow_data_egress,
        last_error=server.last_error or '',
        tools=tuple(_tool_view(tool) for tool in tools),
    )
