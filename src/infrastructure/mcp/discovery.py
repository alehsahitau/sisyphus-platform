"""Discovery пользовательского MCP-сервера по URL и токену.

Менеджер создаётся на один вызов и закрывается сразу: ключ не должен переживать
операцию, а каталог хранится в БД без секретов.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.agent_core.mcp.settings import MCPConfig, MCPServerConfig
from src.domain.mcp import DiscoveredMCPTool
from src.domain.secret_egress import ensure_egress_allowed
from src.infrastructure.mcp.client import MCPClientManager
from src.infrastructure.security.secret_redaction import SecretRedactor

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from src.application.secrets.dto import SecretValue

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

    async def list_tools(
        self,
        *,
        url: str,
        token: SecretValue | None,
        allowed_hosts: Sequence[str] = (),
    ) -> list[DiscoveredMCPTool]:
        """Вернуть каталог инструментов (любой сбой пробрасывается адаптером).

        Перед открытием соединения проверяются egress-хосты секрета и URL/DNS
        тем же `UrlGuard`, что и web-fetch: доменная валидация сама по себе не
        исключает private IP. Сырое значение раскрывается только здесь, на
        границе создания MCP-клиента.
        """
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
        token_text: str | None = None
        hosts: tuple[str, ...] = ()
        redactor: SecretRedactor | None = None
        if token is not None:
            hosts = tuple(allowed_hosts)
            ensure_egress_allowed(hosts, url)
            token_text = token.reveal()
            redactor = SecretRedactor([token_text])
        manager = MCPClientManager(
            config,
            token=token_text,
            extra_allowed_hosts=self.extra_allowed_hosts,
            token_allowed_hosts=frozenset(hosts) if token_text is not None else None,
            redactor=redactor,
        )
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
