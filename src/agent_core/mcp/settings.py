"""Конфигурация MCP-серверов (`config/mcp.toml`, префикс `MCP_`).

Секретов в TOML нет: токены/ключи серверов задаются через env или secrets_dir.
По умолчанию MCP выключен; включение — явное продуктовое решение.
"""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import Field, model_validator

from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection

#: Транспорт MCP: локальный процесс или удалённый HTTP.
type MCPTransport = Literal['stdio', 'http']


class MCPServerConfig(ConfigSection):
    """Описание одного MCP-сервера.

    Attributes:
        name: Уникальное имя сервера (попадает в namespace инструментов).
        transport: `stdio` для локального процесса, `http` для удалённого.
        command: Команда запуска для `stdio`.
        args: Аргументы команды `stdio`.
        env_passthrough: Имена переменных окружения, которые нужно передать
            дочернему процессу (секреты не хранятся в TOML).
        url: URL для `http`.
        bearer_token_env: Имя env-переменной с Bearer-токеном для `http`.
        timeout_sec: Таймаут чтения ответа MCP-сервера.
        allowed_tools: Явный allow-list инструментов; пустой — ничего не разрешено.
        write_tools: Подмножество `allowed_tools`, которое меняет внешнее
            состояние. Каждый вызов такого инструмента требует подтверждения
            человеком; всё остальное считается чтением.
        allow_remote: Разрешить ли удалённый транспорт (двойной opt-in).
    """

    name: str = Field(min_length=1, pattern=r'^[a-z0-9_\-]+$')
    transport: MCPTransport = 'stdio'
    command: str | None = None
    args: tuple[str, ...] = ()
    env_passthrough: tuple[str, ...] = ()
    url: str | None = None
    bearer_token_env: str | None = None
    timeout_sec: float = Field(default=30.0, gt=0)
    allowed_tools: tuple[str, ...] = ()
    write_tools: tuple[str, ...] = ()
    allow_remote: bool = False

    @model_validator(mode='after')
    def _check_transport(self) -> MCPServerConfig:
        """Проверить обязательные поля транспорта и risk-класс инструментов."""
        if self.transport == 'stdio' and not self.command:
            raise ValueError(f'MCP-сервер {self.name!r}: для stdio обязателен command')
        if self.transport == 'http' and not self.url:
            raise ValueError(f'MCP-сервер {self.name!r}: для http обязателен url')
        if self.transport == 'stdio' and self.bearer_token_env:
            raise ValueError(f'MCP-сервер {self.name!r}: bearer_token_env применим только к http')
        unlisted = set(self.write_tools) - set(self.allowed_tools)
        if unlisted:
            raise ValueError(
                f'MCP-сервер {self.name!r}: write_tools вне allowed_tools: {sorted(unlisted)}',
            )
        return self


class MCPConfig(BaseAppConfig):
    """Главный конфиг MCP-слоя.

    Attributes:
        enabled: Глобальный выключатель админских серверов; по умолчанию `false`.
        default_deny: Неразрешённые серверы/инструменты запрещены (инвариант).
        servers: Объявленные серверы и их allow-list.
        user_connectors_enabled: Разрешить пользователю добавлять свои HTTP MCP.
        max_servers_per_user: Лимит серверов на пользователя.
        max_tools_per_server: Лимит инструментов одного сервера.
        user_timeout_sec: Таймаут discovery/вызова пользовательского сервера.
        tool_search_enabled: Мастер-выключатель поиска по MCP-инструментам
            (`MCP_TOOL_SEARCH_ENABLED`); по умолчанию включён при наличии MCP.
        tool_search_native_enabled: Opt-in provider-native поиск
            (`MCP_TOOL_SEARCH_NATIVE_ENABLED`): отложенные схемы MCP уходят
            провайдеру; только для сертифицированного прямого провайдера и без
            fallback-провайдеров. По умолчанию выключен.
    """

    model_config = BaseAppConfig.build_config(env_prefix='MCP_')
    config_files: ClassVar[tuple[str, ...]] = ('config/mcp.toml',)

    enabled: bool = False
    default_deny: bool = True
    servers: tuple[MCPServerConfig, ...] = ()
    user_connectors_enabled: bool = False
    max_servers_per_user: int = Field(default=5, ge=1, le=20)
    max_tools_per_server: int = Field(default=40, ge=1, le=200)
    user_timeout_sec: float = Field(default=30.0, gt=0)
    tool_search_enabled: bool = True
    tool_search_native_enabled: bool = False

    def check_invariants(self) -> None:
        """Имена серверов уникальны; default_deny нельзя отключить."""
        names = [server.name for server in self.servers]
        if len(names) != len(set(names)):
            raise ValueError('Имена MCP-серверов должны быть уникальны')
        if not self.default_deny:
            raise ValueError('default_deny=false запрещён: MCP работает по принципу default-deny')


__all__ = ['MCPConfig', 'MCPServerConfig', 'MCPTransport']
