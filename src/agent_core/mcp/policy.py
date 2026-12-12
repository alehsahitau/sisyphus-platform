"""Default-deny политика MCP-инструментов.

Политика намеренно не знает про MCP SDK и транспорт: она отвечает на один
вопрос — «разрешён ли этот сервер и этот инструмент модели». Клиент MCP обязан
спрашивать политику **до** подключения инструмента и **до** вызова, а не
полагаться на список, присланный сервером.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256

__all__ = ['MCPPolicy', 'MCPPolicyError', 'MCPServerPolicy', 'tool_alias']

#: Символы, недопустимые в имени инструмента модели.
_UNSAFE_TOOL_CHARS = re.compile(r'[^a-zA-Z0-9_-]')


@dataclass(frozen=True, slots=True)
class MCPServerPolicy:
    """Разрешённый сервер и его инструменты.

    Attributes:
        name: Имя сервера.
        allowed_tools: Явный allow-list инструментов.
        allow_remote: Разрешён ли удалённый транспорт.
        transport: `stdio` или `http`.
    """

    name: str
    allowed_tools: tuple[str, ...] = ()
    allow_remote: bool = False
    transport: str = 'stdio'


class MCPPolicyError(PermissionError):
    """MCP-сервер или инструмент запрещён политикой."""


def _encode_part(part: str) -> str:
    """Сделать часть имени безопасной и инъективной.

    Если исходное имя содержит недопустимые символы, к заменённому варианту
    добавляется короткий хэш оригинала: `foo.bar` и `foo_bar` не должны
    схлопнуться в один инструмент.
    """
    safe = _UNSAFE_TOOL_CHARS.sub('_', part)
    if safe == part:
        return safe
    return f'{safe}__{sha256(part.encode("utf-8")).hexdigest()[:6]}'


def tool_alias(server: str, tool: str) -> str:
    """Построить безопасное имя инструмента: `mcp__<server>__<tool>`.

    Двоеточия и точки недопустимы в именах функций у части провайдеров
    (OpenAI-совместимые API), поэтому небезопасные символы заменяются на `_`
    с хэш-суффиксом. Namespace не даёт серверу подменить доменный инструмент.
    """
    return f'mcp__{_encode_part(server)}__{_encode_part(tool)}'


class MCPPolicy:
    """Проверка доступа к MCP-серверам и инструментам (default-deny).

    Attributes:
        enabled: Глобальный выключатель; при `False` запрещено всё.
        servers: Разрешённые серверы по имени.
    """

    def __init__(self, *, enabled: bool, servers: tuple[MCPServerPolicy, ...] = ()) -> None:
        """Собрать политику из явного списка серверов."""
        self.enabled = enabled
        self.servers = {server.name: server for server in servers}

    @classmethod
    def from_config(cls, config: object) -> MCPPolicy:
        """Собрать политику из `MCPConfig`-совместимого объекта.

        Дублирование типов не нужно: принимается любой объект с атрибутами
        `enabled` и `servers` (dataclass/конфиг), что упрощает тесты.
        """
        enabled = bool(getattr(config, 'enabled', False))
        raw_servers = getattr(config, 'servers', ())
        servers = tuple(
            MCPServerPolicy(
                name=str(getattr(server, 'name')),  # noqa: B009 - duck-typed config section
                allowed_tools=tuple(getattr(server, 'allowed_tools', ())),
                allow_remote=bool(getattr(server, 'allow_remote', False)),
                transport=str(getattr(server, 'transport', 'stdio')),
            )
            for server in raw_servers
        )
        return cls(enabled=enabled, servers=servers)

    def allows(self, server: str, tool: str) -> bool:
        """Разрешён ли вызов `tool` на `server` (default-deny)."""
        if not self.enabled:
            return False
        policy = self.servers.get(server)
        if policy is None:
            return False
        if policy.transport != 'stdio' and not policy.allow_remote:
            return False
        return tool in policy.allowed_tools

    def require(self, server: str, tool: str) -> None:
        """Проверить доступ и поднять `MCPPolicyError`, если запрещено.

        Raises:
            MCPPolicyError: Сервер/инструмент не разрешены.
        """
        if not self.allows(server, tool):
            raise MCPPolicyError(f'MCP-инструмент {tool_alias(server, tool)!r} запрещён политикой.')

    def allowed_tool_names(self) -> tuple[str, ...]:
        """Вернуть namespace-имена всех разрешённых инструментов."""
        if not self.enabled:
            return ()
        names: list[str] = []
        for server in self.servers.values():
            if server.transport != 'stdio' and not server.allow_remote:
                continue
            names.extend(tool_alias(server.name, tool) for tool in server.allowed_tools)
        return tuple(names)
