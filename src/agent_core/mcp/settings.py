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
        result_inline_max_chars: Порог символов, до которого read-only ответ
            внешнего MCP отдаётся inline без выноса по ссылке.
        result_preview_chars: Размер компактного превью при pass-by-reference.
        result_max_artifact_bytes: Жёсткий предел одного сохранённого
            результата MCP в байтах UTF-8.
        result_max_total_bytes: Жёсткий предел всего эфемерного process-local
            хранилища результатов MCP в байтах UTF-8.
        result_max_entries: Максимальное число записей в хранилище результатов.
        result_ttl_sec: Время жизни записи в хранилище результатов (секунды).
        result_slice_max_chars: Максимальный размер одного фрагмента, который
            возвращает `read_mcp_result_slice`.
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
    result_inline_max_chars: int = Field(default=4_000, ge=256, le=20_000)
    result_preview_chars: int = Field(default=1_500, ge=128, le=8_000)
    result_max_artifact_bytes: int = Field(default=262_144, ge=4_096, le=2_097_152)
    result_max_total_bytes: int = Field(default=4_194_304, ge=16_384, le=33_554_432)
    result_max_entries: int = Field(default=64, ge=1, le=512)
    result_ttl_sec: float = Field(default=900.0, gt=0, le=3_600.0)
    result_slice_max_chars: int = Field(default=8_000, ge=256, le=16_000)

    def check_invariants(self) -> None:
        """Имена серверов уникальны; default_deny и лимиты ссылок согласованы."""
        names = [server.name for server in self.servers]
        if len(names) != len(set(names)):
            raise ValueError('Имена MCP-серверов должны быть уникальны')
        if not self.default_deny:
            raise ValueError('default_deny=false запрещён: MCP работает по принципу default-deny')
        if self.result_preview_chars > self.result_inline_max_chars:
            raise ValueError('result_preview_chars не может превышать result_inline_max_chars')
        if self.result_max_artifact_bytes > self.result_max_total_bytes:
            raise ValueError('result_max_artifact_bytes не может превышать result_max_total_bytes')


__all__ = ['MCPConfig', 'MCPServerConfig', 'MCPTransport']
