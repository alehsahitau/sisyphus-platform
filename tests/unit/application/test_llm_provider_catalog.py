"""Единый каталог app/user LLM-соединений: метаданные, видимость и резерв id."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr
from tests.support.storage import InMemoryUserLLMProviderRepository

from src.agent_core.models.settings import (
    CustomProviderProfile,
    LLMConfig,
    LocalProviderProfile,
    ServerProviderSection,
)
from src.application.errors import InvalidCommandError
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.llm.catalog import ProviderCatalog
from src.application.llm.dto import AddUserLLMProviderCommand
from src.application.llm.service import UserLLMProviderPolicy, UserLLMProviderService
from src.application.shared.dto import SelectionRequest
from src.domain.llm_provider import LLMCompatibility, UserLLMProvider
from src.domain.llm_resolution import ModelPurpose, ProviderSource
from src.infrastructure.llm.app_connections import app_connections_from_llm_config
from src.infrastructure.llm.credentials import ConfigAppCredentialResolver

_ALPHA_SECRET = 'sk-alpha-secret-42'  # noqa: S105 - тестовый секрет
_INTERNAL_SECRET = 'sk-internal-secret-42'  # noqa: S105 - тестовый секрет
_SERVER_SECRET = 'sk-server-secret'  # noqa: S105 - тестовый секрет


def _config() -> LLMConfig:
    return LLMConfig(
        default_provider='ollama',
        ollama=LocalProviderProfile(model='qwen3:8b', base_url='http://127.0.0.1:11434'),
        custom={
            'alpha': CustomProviderProfile(
                model='m1',
                label='Alpha',
                base_url='https://alpha.example/v1',
                models=('m1', 'm2'),
                allowed_models=('m1',),
                credential_ref='ALPHA_API_KEY',
            ),
            'internal': CustomProviderProfile(
                model='m3',
                label='Internal',
                base_url='https://internal.example/v1',
                user_selectable=False,
                credential_ref='INTERNAL_API_KEY',
            ),
        },
        server_provider=ServerProviderSection(
            enabled=True,
            label='Zen',
            base_url='https://zen.example/v1',
            model='zen-model',
            api_key=SecretStr(_SERVER_SECRET),
            headers={'x-session': 's'},
        ),
    )


def _user_provider(*, user_id: str, provider_id: str) -> UserLLMProvider:
    return UserLLMProvider(
        provider_id=provider_id,
        user_id=user_id,
        label=f'Mine {user_id}',
        base_url='https://mine.example/v1',
        compatibility=LLMCompatibility.OPENAI_CHAT,
        default_model='mine-1',
        models=('mine-1',),
    )


def test_app_catalog_builds_from_existing_config_profiles_without_secrets() -> None:
    """App-записи берутся из LLMConfig, включая custom и server, без значений ключей."""
    config = _config()

    connections = app_connections_from_llm_config(config)
    by_id = {item.provider_id: item for item in connections}

    assert {'ollama', 'mistral', 'openai', 'deepseek', 'alpha', 'internal', 'server'} == set(by_id)
    assert by_id['alpha'].source is ProviderSource.APP
    assert by_id['alpha'].label == 'Alpha'
    assert by_id['alpha'].models == ('m1', 'm2')
    assert by_id['alpha'].allowed_models == ('m1',)
    assert by_id['alpha'].credential_ref == 'ALPHA_API_KEY'
    assert by_id['internal'].user_selectable is False
    assert by_id['server'].label == 'Zen'
    assert by_id['server'].default_model == 'zen-model'
    assert by_id['ollama'].requires_api_key is False

    rendered = f'{connections!r} {tuple(by_id.values())!r}'
    for secret in (_ALPHA_SECRET, _INTERNAL_SECRET, _SERVER_SECRET):
        assert secret not in rendered
    assert not hasattr(by_id['alpha'], 'api_key')


def test_app_catalog_resolves_different_custom_credentials_via_credential_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Разные custom endpoint'ы получают ключ по своей credential_ref."""
    config = _config()
    connections = {item.provider_id: item for item in app_connections_from_llm_config(config)}
    monkeypatch.setenv('ALPHA_API_KEY', _ALPHA_SECRET)
    monkeypatch.setenv('INTERNAL_API_KEY', _INTERNAL_SECRET)
    credentials = ConfigAppCredentialResolver(config)

    assert credentials.resolve(connections['alpha']) == _ALPHA_SECRET
    assert credentials.resolve(connections['internal']) == _INTERNAL_SECRET
    assert credentials.has_credential(connections['alpha']) is True
    assert _ALPHA_SECRET not in repr(credentials)
    assert _ALPHA_SECRET not in repr(connections['alpha'])


async def test_catalog_visibility_owner_scope_and_internal_only_app() -> None:
    """CHAT скрывает user_selectable=false и чужих; internal видит только app."""
    repo = InMemoryUserLLMProviderRepository()
    await repo.create(_user_provider(user_id='u1', provider_id='mine'))
    await repo.create(_user_provider(user_id='u2', provider_id='mine'))
    connections = app_connections_from_llm_config(_config())
    catalog = ProviderCatalog(
        app_connections=connections,
        user_repository=repo,
        user_providers_enabled=True,
    )

    chat_u1 = await catalog.list_connections(user_id='u1', purpose=ModelPurpose.CHAT)
    chat_u2 = await catalog.list_connections(user_id='u2', purpose=ModelPurpose.CHAT)
    internal_u1 = await catalog.list_connections(user_id='u1', purpose=ModelPurpose.INTERNAL)

    chat_ids_u1 = [item.provider_id for item in chat_u1]
    chat_ids_u2 = [item.provider_id for item in chat_u2]
    internal_ids = [item.provider_id for item in internal_u1]

    assert 'alpha' in chat_ids_u1
    assert 'server' in chat_ids_u1
    assert 'internal' not in chat_ids_u1
    assert 'mine' in chat_ids_u1
    assert 'mine' in chat_ids_u2
    assert 'internal' in internal_ids
    assert 'mine' not in internal_ids
    assert all(item.source is ProviderSource.APP for item in internal_u1)
    assert all(
        not (item.provider_id == 'mine' and item.label != 'Mine u1')
        for item in chat_u1
        if item.source is ProviderSource.USER
    )
    assert catalog.is_reserved('alpha') is True
    assert catalog.is_reserved('internal') is True


async def test_catalog_models_for_server_uses_cached_catalog() -> None:
    """Модели server-соединения берутся из кэша `/models`, а не из статики."""
    catalog = ProviderCatalog(
        app_connections=app_connections_from_llm_config(_config()),
    )
    server = catalog.app_connection('server')
    assert server is not None

    models = await catalog.models_for(server)

    assert models == ('zen-model',)


@pytest.mark.parametrize('provider_id', ['ollama', 'server', 'qwen3'])
async def test_service_rejects_reserved_app_provider_id(provider_id: str) -> None:
    """Создание пользовательского провайдера с app-идентификатором отклоняется."""
    repo = InMemoryUserLLMProviderRepository()
    service = UserLLMProviderService(
        repository=repo,
        policy=UserLLMProviderPolicy(enabled=True),
        id_factory=lambda: provider_id,
    )

    with pytest.raises(InvalidCommandError, match='зарезервирован'):
        await service.add(
            AddUserLLMProviderCommand(
                user_id='u1',
                label='Mine',
                base_url='https://mine.example/v1',
                compatibility='openai_chat',
                default_model='m1',
                models=('m1',),
            )
        )
    assert await repo.list_for_user(user_id='u1') == []


async def test_service_rejects_custom_app_provider_id_collision() -> None:
    """Пользователь не может занять id custom app-соединения из каталога."""
    repo = InMemoryUserLLMProviderRepository()
    catalog = ProviderCatalog(app_connections=app_connections_from_llm_config(_config()))
    service = UserLLMProviderService(
        repository=repo,
        policy=UserLLMProviderPolicy(enabled=True),
        id_factory=lambda: 'alpha',
        catalog=catalog,
    )

    with pytest.raises(InvalidCommandError, match='зарезервирован'):
        await service.add(
            AddUserLLMProviderCommand(
                user_id='u1',
                label='Mine',
                base_url='https://mine.example/v1',
                compatibility='openai_chat',
                default_model='m1',
                models=('m1',),
            )
        )


def test_catalog_repr_has_no_secret_refs_values() -> None:
    """Read-model каталога и соединений не содержит значений ключей."""
    config = LLMConfig(
        default_provider='alpha',
        custom={
            'alpha': CustomProviderProfile(
                model='m1',
                base_url='https://alpha.example/v1',
                api_key=SecretStr(_ALPHA_SECRET),
                credential_ref='ALPHA_API_KEY',
            )
        },
    )
    catalog = ProviderCatalog(app_connections=app_connections_from_llm_config(config))
    rendered = f'{catalog!r} {catalog.app_connections()!r} {catalog.app_connection("alpha")!r}'

    assert _ALPHA_SECRET not in rendered
    assert 'ALPHA_API_KEY' in rendered


class _SelectionRegistry:
    """Минимальный реестр для серверной проверки выбора модели."""

    default_agent = 'assistant'

    def names(self) -> tuple[str, ...]:
        return ('assistant',)

    def check_access(self, name: str | None, *, user_role: str | None = None) -> Any:
        del name, user_role
        return type('_Spec', (), {'name': 'assistant', 'provider': None})()


def test_selection_uses_catalog_allowed_models_and_hidden_policy() -> None:
    """Серверный выбор проверяет allowlist app-соединения и скрытые профили."""
    catalog = ProviderCatalog(app_connections=app_connections_from_llm_config(_config()))
    resolver = ResolveAgentSelectionUseCase(registry=_SelectionRegistry(), catalog=catalog)

    allowed = resolver.execute(SelectionRequest(modes={'model': 'alpha:m1'}))
    default_alpha = resolver.execute(SelectionRequest(modes={'model': 'alpha'}))

    assert (allowed.provider, allowed.model) == ('alpha', 'm1')
    assert (default_alpha.provider, default_alpha.model) == ('alpha', 'm1')
    with pytest.raises(ValueError, match='не разрешена'):
        resolver.execute(SelectionRequest(modes={'model': 'alpha:m2'}))
    with pytest.raises(ValueError, match='Недопустимый профиль'):
        resolver.execute(SelectionRequest(modes={'model': 'internal:m3'}))


async def test_service_catalog_uses_provider_catalog_visibility() -> None:
    """Каталог сервиса строится из того же read-model: скрытый app и user_selectable."""
    repo = InMemoryUserLLMProviderRepository()
    await repo.create(_user_provider(user_id='u1', provider_id='mine'))
    catalog = ProviderCatalog(
        app_connections=app_connections_from_llm_config(_config()),
        user_repository=repo,
        user_providers_enabled=True,
    )
    service = UserLLMProviderService(
        repository=repo,
        policy=UserLLMProviderPolicy(enabled=True),
        catalog=catalog,
    )

    options = await service.catalog(user_id='u1')
    ids = [item.id for item in options]

    assert 'alpha:m1' in ids
    assert 'alpha:m2' not in ids
    assert 'internal:m3' not in ids
    assert 'mine:mine-1' in ids
    assert any(item.label == 'Alpha · m1' for item in options)
    assert any(item.label == 'Mine u1 · mine-1' and item.preferred for item in options)
