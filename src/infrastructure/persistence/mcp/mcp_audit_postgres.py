"""PostgreSQL-аудит вызовов пользовательских MCP-инструментов."""

from __future__ import annotations

from typing import Any

__all__ = ['PostgresMCPAuditRepository']


class PostgresMCPAuditRepository:
    """Пишет только метаданные вызова: без аргументов, результата и токена."""

    def __init__(self, *, pool: Any) -> None:
        """Привязать репозиторий к общему пулу."""
        self._pool = pool

    async def record(
        self,
        *,
        user_id: str,
        server_id: str,
        tool_name: str,
        status: str,
        reason_code: str,
        args_digest: str,
        now: Any,
    ) -> None:
        """Сохранить событие вызова."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                'INSERT INTO app.mcp_call_events '
                '(user_id, server_id, tool_name, status, reason_code, args_digest, created_at) '
                'VALUES (%s, %s, %s, %s, %s, %s, %s)',
                (user_id, server_id, tool_name, status, reason_code, args_digest, now),
            )
