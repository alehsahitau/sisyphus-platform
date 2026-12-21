# ruff: noqa: S608 - весь SQL статический; подставляются только константы колонок.

"""PostgreSQL-реализация каталога пользовательских MCP-серверов."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, LiteralString

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from src.application.errors import NotFoundError, VersionConflictError
from src.domain.mcp import MCPToolRisk, UserMCPServer, UserMCPServerStatus, UserMCPTool
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Sequence

    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresUserMCPRepository']
_log = get_logger(__name__)


_SERVER_COLUMNS = (
    'server_id, user_id, name, url, status, revision, allow_data_egress, last_error, created_at, updated_at'
)
_TOOL_COLUMNS = (
    't.server_id, s.user_id, t.name, t.description, t.input_schema, t.schema_hash, t.risk, t.enabled, t.discovered_at'
)


def _to_server(row: dict[str, Any]) -> UserMCPServer:
    """Строка `app.mcp_servers` → доменный сервер."""
    return UserMCPServer(
        server_id=str(row['server_id']),
        user_id=str(row['user_id']),
        name=str(row['name']),
        url=str(row['url']),
        status=UserMCPServerStatus(str(row['status'])),
        revision=int(row['revision']),
        allow_data_egress=bool(row['allow_data_egress']),
        last_error=row['last_error'],
        created_at=row['created_at'],
        updated_at=row['updated_at'],
    )


def _to_tool(row: dict[str, Any]) -> UserMCPTool:
    """Строка `app.mcp_server_tools` → доменный инструмент."""
    return UserMCPTool(
        server_id=str(row['server_id']),
        user_id=str(row['user_id']),
        name=str(row['name']),
        description=str(row['description'] or ''),
        input_schema=dict(row['input_schema'] or {}),
        schema_hash=str(row['schema_hash']),
        risk=MCPToolRisk(str(row['risk'])),
        enabled=bool(row['enabled']),
        discovered_at=row['discovered_at'],
    )


class PostgresUserMCPRepository:
    """Каталог серверов и инструментов; ревизия меняется атомарно с каталогом."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Привязать репозиторий к общему пулу."""
        self._pool = pool

    async def _fetch_one(
        self, conn: AsyncConnection[Any], sql: LiteralString, params: tuple[Any, ...]
    ) -> dict[str, Any] | None:
        """Выполнить запрос и вернуть одну строку как dict."""
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(sql, params)
            return await cur.fetchone()

    async def list_servers(self, *, user_id: str) -> list[UserMCPServer]:
        """Серверы пользователя, свежие сверху."""
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f'SELECT {_SERVER_COLUMNS} FROM app.mcp_servers WHERE user_id = %s ORDER BY updated_at DESC',
                (user_id,),
            )
            return [_to_server(row) for row in await cur.fetchall()]

    async def get_server(self, *, user_id: str, server_id: str) -> UserMCPServer | None:
        """Сервер владельца либо `None`."""
        async with self._pool.connection() as conn:
            row = await self._fetch_one(
                conn,
                f'SELECT {_SERVER_COLUMNS} FROM app.mcp_servers WHERE server_id = %s AND user_id = %s',
                (server_id, user_id),
            )
        return _to_server(row) if row is not None else None

    async def get_server_by_name(self, *, user_id: str, name: str) -> UserMCPServer | None:
        """Сервер по slug в рамках пользователя."""
        async with self._pool.connection() as conn:
            row = await self._fetch_one(
                conn,
                f'SELECT {_SERVER_COLUMNS} FROM app.mcp_servers WHERE user_id = %s AND name = %s',
                (user_id, name),
            )
        return _to_server(row) if row is not None else None

    async def create_server(self, server: UserMCPServer) -> UserMCPServer:
        """Создать сервер; дубликат имени → `VersionConflictError`."""
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            try:
                await cur.execute(
                    'INSERT INTO app.mcp_servers '
                    '(server_id, user_id, name, url, status, revision, allow_data_egress, last_error) '
                    'VALUES (%s, %s, %s, %s, %s, 1, %s, %s) RETURNING ' + _SERVER_COLUMNS,
                    (
                        server.server_id,
                        server.user_id,
                        server.name,
                        server.url,
                        server.status.value,
                        server.allow_data_egress,
                        server.last_error,
                    ),
                )
            except Exception as exc:
                if type(exc).__name__ == 'UniqueViolation':
                    raise VersionConflictError('Сервер с таким именем уже добавлен.') from exc
                raise
            row = await cur.fetchone()
        if row is None:
            raise NotFoundError('MCP-сервер не создан.')
        return _to_server(row)

    async def update_server(self, server: UserMCPServer, *, expected_revision: int) -> UserMCPServer:
        """Обновить сервер с optimistic locking."""
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                'UPDATE app.mcp_servers SET status = %s, allow_data_egress = %s, last_error = %s, '
                'revision = revision + 1, updated_at = NOW() '
                'WHERE server_id = %s AND user_id = %s AND revision = %s RETURNING ' + _SERVER_COLUMNS,
                (
                    server.status.value,
                    server.allow_data_egress,
                    server.last_error,
                    server.server_id,
                    server.user_id,
                    expected_revision,
                ),
            )
            row = await cur.fetchone()
            if row is None:
                existing = await self._fetch_one(
                    conn,
                    'SELECT revision FROM app.mcp_servers WHERE server_id = %s AND user_id = %s',
                    (server.server_id, server.user_id),
                )
                if existing is None:
                    raise NotFoundError('MCP-сервер не найден.')
                raise VersionConflictError('MCP-сервер изменён: обновите страницу.')
        return _to_server(row)

    async def delete_server(self, *, user_id: str, server_id: str) -> None:
        """Удалить сервер; инструменты уходят каскадом."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute('DELETE FROM app.mcp_servers WHERE server_id = %s AND user_id = %s', (server_id, user_id))

    async def list_tools(self, *, user_id: str, server_id: str) -> list[UserMCPTool]:
        """Инструменты сервера."""
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                f'SELECT {_TOOL_COLUMNS} FROM app.mcp_server_tools AS t '
                'JOIN app.mcp_servers AS s ON s.server_id = t.server_id '
                'WHERE t.server_id = %s AND s.user_id = %s ORDER BY t.name',
                (server_id, user_id),
            )
            return [_to_tool(row) for row in await cur.fetchall()]

    async def list_tools_for_servers(self, *, user_id: str, server_ids: Sequence[str]) -> dict[str, list[UserMCPTool]]:
        """Каталоги серверов пользователя одним запросом; сервер без инструментов — пустой список."""
        ids = list(server_ids)
        if not ids:
            return {}
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            # LEFT JOIN, чтобы ключ попал в результат даже без инструментов: иначе
            # вызывающий не отличит пустой каталог от отсутствующего сервера.
            await cur.execute(
                'SELECT s.server_id AS server_id, s.user_id AS user_id, t.name, t.description, t.input_schema, '
                't.schema_hash, t.risk, t.enabled, t.discovered_at '
                'FROM app.mcp_servers AS s '
                'LEFT JOIN app.mcp_server_tools AS t ON t.server_id = s.server_id '
                'WHERE s.server_id = ANY(%s) AND s.user_id = %s '
                'ORDER BY s.server_id, t.name',
                (ids, user_id),
            )
            rows = await cur.fetchall()
        catalogs: dict[str, list[UserMCPTool]] = {}
        for row in rows:
            tools = catalogs.setdefault(str(row['server_id']), [])
            if row['name'] is not None:
                tools.append(_to_tool(row))
        return catalogs

    async def replace_tools(self, *, user_id: str, server_id: str, tools: list[UserMCPTool]) -> None:
        """Заменить каталог; подтверждение сохраняется только при том же хэше."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                'SELECT t.name, t.enabled, t.schema_hash FROM app.mcp_server_tools AS t '
                'JOIN app.mcp_servers AS s ON s.server_id = t.server_id '
                'WHERE t.server_id = %s AND s.user_id = %s FOR UPDATE',
                (server_id, user_id),
            )
            previous = {str(row['name']): row for row in await cur.fetchall()}
            if not previous and not await self._server_exists(cur, user_id=user_id, server_id=server_id):
                raise NotFoundError('MCP-сервер не найден.')
            for tool in tools:
                old = previous.get(tool.name)
                enabled = bool(old['enabled']) and str(old['schema_hash']) == tool.schema_hash if old else False
                await cur.execute(
                    'INSERT INTO app.mcp_server_tools '
                    '(server_id, name, description, input_schema, schema_hash, risk, enabled, discovered_at) '
                    'VALUES (%s, %s, %s, %s, %s, %s, %s, NOW()) '
                    'ON CONFLICT (server_id, name) DO UPDATE SET '
                    'description = EXCLUDED.description, input_schema = EXCLUDED.input_schema, '
                    'schema_hash = EXCLUDED.schema_hash, risk = EXCLUDED.risk, '
                    'enabled = EXCLUDED.enabled, discovered_at = NOW()',
                    (
                        server_id,
                        tool.name,
                        tool.description,
                        Jsonb(tool.input_schema),
                        tool.schema_hash,
                        tool.risk.value,
                        enabled,
                    ),
                )
            names = [tool.name for tool in tools]
            await cur.execute(
                'DELETE FROM app.mcp_server_tools WHERE server_id = %s AND NOT (name = ANY(%s))',
                (server_id, names),
            )
            _log.debug(
                'каталог MCP-инструментов заменён',
                extra={'server_id': server_id, 'user_id': user_id, 'count': len(tools)},
            )

    async def set_tool_enabled(
        self,
        *,
        user_id: str,
        server_id: str,
        tool_name: str,
        enabled: bool,
    ) -> UserMCPTool:
        """Подтвердить/отозвать инструмент и поднять ревизию сервера (атомарно)."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                'UPDATE app.mcp_server_tools AS t SET enabled = %s '
                'FROM app.mcp_servers AS s '
                'WHERE t.server_id = s.server_id AND s.user_id = %s AND t.server_id = %s AND t.name = %s '
                'RETURNING t.server_id, s.user_id, t.name, t.description, t.input_schema, t.schema_hash, '
                't.risk, t.enabled, t.discovered_at',
                (enabled, user_id, server_id, tool_name),
            )
            row = await cur.fetchone()
            if row is None:
                raise NotFoundError('MCP-инструмент не найден.')
            await cur.execute(
                'UPDATE app.mcp_servers SET revision = revision + 1, updated_at = NOW() '
                'WHERE server_id = %s AND user_id = %s',
                (server_id, user_id),
            )
        return _to_tool(row)

    async def list_exposed(self, *, user_id: str) -> list[tuple[UserMCPServer, UserMCPTool]]:
        """Активные серверы и подтверждённые инструменты."""
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                'SELECT s.server_id, s.user_id, s.name, s.url, s.status, s.revision, s.allow_data_egress, '
                's.last_error, s.created_at, s.updated_at, '
                't.name AS tool_name, t.description AS tool_description, t.input_schema, t.schema_hash, '
                't.risk, t.enabled, t.discovered_at '
                'FROM app.mcp_servers AS s JOIN app.mcp_server_tools AS t ON t.server_id = s.server_id '
                "WHERE s.user_id = %s AND s.status = 'active' AND t.enabled "
                'ORDER BY s.name, t.name',
                (user_id,),
            )
            pairs: list[tuple[UserMCPServer, UserMCPTool]] = []
            for row in await cur.fetchall():
                server = _to_server(row)
                tool = _to_tool({**row, 'name': row['tool_name'], 'description': row['tool_description']})
                pairs.append((server, tool))
            return pairs

    @staticmethod
    async def _server_exists(
        cur: Any,
        *,
        user_id: str,
        server_id: str,
    ) -> bool:
        """Проверить владение сервером внутри открытого курсора."""
        await cur.execute(
            'SELECT 1 FROM app.mcp_servers WHERE server_id = %s AND user_id = %s',
            (server_id, user_id),
        )
        return await cur.fetchone() is not None
