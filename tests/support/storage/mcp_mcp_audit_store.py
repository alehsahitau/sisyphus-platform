"""In-memory аудит вызовов пользовательских MCP-инструментов (тесты)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime


@dataclass(frozen=True, slots=True)
class MCPCallAuditRecord:
    """Одно событие вызова: без аргументов, результата и токена."""

    user_id: str
    server_id: str
    tool_name: str
    status: str
    reason_code: str
    args_digest: str
    created_at: datetime


@dataclass(slots=True)
class InMemoryMCPAuditRepository:
    """Список событий в памяти процесса."""

    records: list[MCPCallAuditRecord] = field(default_factory=list)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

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
        """Сохранить событие вызова."""
        async with self._lock:
            self.records.append(
                MCPCallAuditRecord(
                    user_id=user_id,
                    server_id=server_id,
                    tool_name=tool_name,
                    status=status,
                    reason_code=reason_code,
                    args_digest=args_digest,
                    created_at=now or datetime.now(tz=UTC),
                )
            )


__all__ = [
    'InMemoryMCPAuditRepository',
]
