"""Derivation несекретных имён ключей (`RequiredCredentialsResolver`).

Резолвер отвечает на вопрос «какие каналы понадобятся клиенту на resume», а не
«есть ли у сервера ключ»: значения ключей он не видит, поэтому тесты проверяют
только имена и деградацию источников.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

import pytest

from src.application.llm.dto import UserLLMProviderView
from src.application.mcp.dto import MCPServerView, MCPToolView, UserMCPServersQuery
from src.application.runs.credentials import RequiredCredentialsResolver

if TYPE_CHECKING:
    from src.application.llm.service import UserLLMProviderService
    from src.application.mcp.service import UserMCPService

_USER = 'usr_1'
_SERVER_PROVIDER = 'server'


def _provider(
    provider_id: str,
    *,
    requires_api_key: bool = True,
    enabled: bool = True,
) -> UserLLMProviderView:
    """Представление пользовательского провайдера без секретов."""
    return UserLLMProviderView(
        provider_id=provider_id,
        label=provider_id,
        base_url='https://llm.example/v1',
        compatibility='openai',
        default_model='model-1',
        models=('model-1',),
        enabled=enabled,
        requires_api_key=requires_api_key,
    )


def _server(
    server_id: str,
    *,
    status: str = 'active',
    tools: tuple[bool, ...] = (True,),
) -> MCPServerView:
    """Представление MCP-сервера с инструментами."""
    return MCPServerView(
        server_id=server_id,
        name=server_id,
        url='https://mcp.example/rpc',
        status=status,
        revision=1,
        allow_data_egress=False,
        last_error='',
        tools=tuple(
            MCPToolView(
                name=f'tool-{index}',
                description='',
                risk='read',
                requires_approval=False,
                enabled=enabled,
                schema_text='{}',
            )
            for index, enabled in enumerate(tools)
        ),
    )


class _LLMCatalog:
    """Каталог провайдеров: серверный профиль и список пользователя."""

    def __init__(
        self,
        providers: tuple[UserLLMProviderView, ...] = (),
        *,
        server: str | None = _SERVER_PROVIDER,
        error: Exception | None = None,
    ) -> None:
        self._providers = providers
        self._server = server
        self._error = error

    def server_provider(self) -> Any | None:
        """Серверный провайдер стенда (или `None`, если выключен)."""
        if self._server is None:
            return None
        return _ServerProvider(self._server)

    async def list_providers(self, *, user_id: str) -> list[UserLLMProviderView]:
        """Провайдеры пользователя либо сбой источника."""
        del user_id
        if self._error is not None:
            raise self._error
        return list(self._providers)


@dataclass(frozen=True, slots=True)
class _ServerProvider:
    """Минимум серверного профиля, который читает резолвер."""

    provider_id: str


@dataclass(slots=True)
class _MCPCatalog:
    """Каталог MCP-серверов пользователя с флагом функции."""

    servers: tuple[MCPServerView, ...] = ()
    enabled: bool = True
    error: Exception | None = None
    queries: list[UserMCPServersQuery] = field(default_factory=list)

    @property
    def policy(self) -> Any:
        """Политика функции для резолвера."""
        return _MCPPolicy(self.enabled)

    async def list_servers(self, query: UserMCPServersQuery) -> list[MCPServerView]:
        """Серверы пользователя либо сбой источника."""
        self.queries.append(query)
        if self.error is not None:
            raise self.error
        return list(self.servers)


@dataclass(frozen=True, slots=True)
class _MCPPolicy:
    """Флаги функции MCP, которые читает резолвер."""

    enabled: bool


def _resolver(
    *,
    llm: _LLMCatalog | None = None,
    mcp: _MCPCatalog | None = None,
) -> RequiredCredentialsResolver:
    """Собрать резолвер на двойниках каталогов."""
    return RequiredCredentialsResolver(
        llm=cast('UserLLMProviderService', llm if llm is not None else _LLMCatalog()),
        mcp=cast('UserMCPService', mcp if mcp is not None else _MCPCatalog()),
    )


async def test_server_provider_requires_no_credentials() -> None:
    """Серверный провайдер стенда не требует ключа клиента, даже если он в каталоге."""
    resolver = _resolver(llm=_LLMCatalog(providers=(_provider(_SERVER_PROVIDER),), server=_SERVER_PROVIDER))

    names = await resolver.resolve(user_id=_USER, provider=_SERVER_PROVIDER)

    assert names == ()


async def test_user_provider_requiring_key_is_listed() -> None:
    """Пользовательский провайдер с обязательным ключом попадает в список."""
    resolver = _resolver(llm=_LLMCatalog(providers=(_provider('mistral'), _provider('opencode'))))

    names = await resolver.resolve(user_id=_USER, provider='opencode')

    assert names == ('llm:opencode',)


async def test_user_provider_without_key_requirement_is_not_listed() -> None:
    """Локальный провайдер без ключа и невыбранный провайдер в список не входят."""
    resolver = _resolver(llm=_LLMCatalog(providers=(_provider('local', requires_api_key=False),)))

    names = await resolver.resolve(user_id=_USER, provider='local')

    assert names == ()


async def test_disabled_provider_still_reports_required_key() -> None:
    """Выключенный провайдер не скрывает требование ключа: это дефект настройки."""
    resolver = _resolver(llm=_LLMCatalog(providers=(_provider('disabled', enabled=False),)))

    names = await resolver.resolve(user_id=_USER, provider='disabled')

    assert names == ('llm:disabled',)


async def test_mcp_enabled_server_with_enabled_tool_is_listed() -> None:
    """Активный сервер с включённым инструментом попадает в список."""
    resolver = _resolver(mcp=_MCPCatalog(servers=(_server('srv-1', tools=(False, True)),)))

    names = await resolver.resolve(user_id=_USER, provider='')

    assert names == ('mcp:srv-1',)


@pytest.mark.parametrize(
    'server',
    [
        _server('srv-disabled', status='disabled'),
        _server('srv-error', status='error'),
        _server('srv-no-tools', tools=(False, False)),
    ],
)
async def test_mcp_disabled_server_or_disabled_tool_is_not_listed(server: MCPServerView) -> None:
    """Выключенный сервер, ошибка и сервер без включённых инструментов не попадают в список."""
    resolver = _resolver(mcp=_MCPCatalog(servers=(server,)))

    names = await resolver.resolve(user_id=_USER, provider='')

    assert names == ()


async def test_mcp_policy_disabled_hides_all_servers() -> None:
    """При выключенной функции каталог MCP не читается вовсе."""
    catalog = _MCPCatalog(servers=(_server('srv-1'),), enabled=False)
    resolver = _resolver(mcp=catalog)

    names = await resolver.resolve(user_id=_USER, provider='')

    assert names == ()
    assert catalog.queries == []


async def test_credentials_are_sorted_and_deduplicated() -> None:
    """Порядок стабилен, повторы одного сервера не дублируются."""
    resolver = _resolver(
        llm=_LLMCatalog(providers=(_provider('zulu'),)),
        mcp=_MCPCatalog(servers=(_server('srv-2'), _server('srv-1'), _server('srv-2'))),
    )

    names = await resolver.resolve(user_id=_USER, provider='zulu')

    assert names == ('llm:zulu', 'mcp:srv-1', 'mcp:srv-2')


async def test_llm_source_failure_keeps_mcp_names(caplog: pytest.LogCaptureFixture) -> None:
    """Сбой каталога провайдеров не теряет MCP-имена и пишет WARNING."""
    resolver = _resolver(
        llm=_LLMCatalog(error=RuntimeError('catalog down')),
        mcp=_MCPCatalog(servers=(_server('srv-1'),)),
    )

    with caplog.at_level(logging.WARNING, logger='src.application.runs.credentials'):
        names = await resolver.resolve(user_id=_USER, provider='mistral')

    assert names == ('mcp:srv-1',)
    warnings = [item for item in caplog.records if item.getMessage() == 'credentials: не удалось вычислить']
    assert len(warnings) == 1
    assert warnings[0].levelno == logging.WARNING
    assert warnings[0].__dict__['source'] == 'llm'
    assert warnings[0].__dict__['error_type'] == 'RuntimeError'


async def test_mcp_source_failure_keeps_llm_name(caplog: pytest.LogCaptureFixture) -> None:
    """Сбой каталога MCP не блокирует приём и не теряет LLM-имя."""
    resolver = _resolver(
        llm=_LLMCatalog(providers=(_provider('mistral'),)),
        mcp=_MCPCatalog(error=RuntimeError('catalog down')),
    )

    with caplog.at_level(logging.WARNING, logger='src.application.runs.credentials'):
        names = await resolver.resolve(user_id=_USER, provider='mistral')

    assert names == ('llm:mistral',)
    warnings = [item for item in caplog.records if item.getMessage() == 'credentials: не удалось вычислить']
    assert warnings[0].__dict__['source'] == 'mcp'
