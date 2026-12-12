"""Discovery пользовательского MCP-сервера по URL и токену.

Менеджер создаётся на один вызов и закрывается сразу: ключ не должен переживать
операцию, а каталог хранится в БД без секретов.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.agent_core.mcp.settings import MCPConfig, MCPServerConfig
from src.domain.mcp import DiscoveredMCPTool
from src.infrastructure.http.url_guard import UrlGuard
from src.infrastructure.mcp.client import MCPClientManager

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ['MCPHttpDiscovery']

#: Имя синтетического сервера для discovery (в БД не попадает).
_DISCOVERY_SERVER = 'user_discovery'

#: Таймаут discovery: пользователь ждёт ответ в UI.
_DISCOVERY_TIMEOUT_SEC = 20.0


@dataclass(slots=True)
class MCPHttpDiscovery:
    """`MCPDiscoveryPort` поверх streamable HTTP."""

    timeout_sec: float = _DISCOVERY_TIMEOUT_SEC
    extra_allowed_hosts: frozenset[str] = frozenset()

    async def list_tools(self, *, url: str, token: str | None) -> list[DiscoveredMCPTool]:
        """Вернуть каталог инструментов (любой сбой пробрасывается адаптером).

        Перед открытием соединения тот же сетевой гард, что у web-fetch, проверяет
        резолв хоста: доменная валидация URL сама по себе не исключает private IP.
        """
        guard = UrlGuard(extra_allowed_hosts=self.extra_allowed_hosts)
        guard.validate(url)
        await guard.ensure_public_host(url)
        config = MCPConfig(
            enabled=True,
            servers=(
                MCPServerConfig(
                    name=_DISCOVERY_SERVER,
                    transport='http',
                    url=url,
                    allow_remote=True,
                    timeout_sec=self.timeout_sec,
                ),
            ),
        )
        manager = MCPClientManager(config, token=token)
        try:
            specs = await manager.list_tools(_DISCOVERY_SERVER)
        finally:
            await manager.aclose()
        return [_to_domain(spec) for spec in specs]


def _to_domain(spec: Mapping[str, object] | object) -> DiscoveredMCPTool:
    """Привести `MCPToolSpec` к доменному `DiscoveredMCPTool`."""
    return DiscoveredMCPTool(
        name=str(getattr(spec, 'name', '') or ''),
        description=str(getattr(spec, 'description', '') or ''),
        input_schema=dict(getattr(spec, 'input_schema', {}) or {}),
    )
