"""Единый `ModelResolver`: видимость, allowlist, owner-scope, credential и egress."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from tests.support.secrets import build_test_secrets_service, save_test_secret
from tests.support.storage import InMemoryUserLLMProviderRepository

from src.application.llm.catalog import ProviderCatalog
from src.application.llm.resolver import ModelResolver
from src.domain.llm_provider import LLMCompatibility, UserLLMProvider
from src.domain.llm_resolution import (
    MissingModelCredentialError,
    ModelEgressError,
    ModelForbiddenError,
    ModelNotAllowedError,
    ModelPurpose,
    ModelResolutionCode,
    ProviderConnection,
    ProviderSource,
    UnknownModelProviderError,
)
from src.domain.secret_bindings import llm_provider_binding_key
from src.domain.secrets_vault import SecretScope

if TYPE_CHECKING:
    from src.application.secrets.service import UserSecretsService

_NOW = datetime(2026, 12, 1, tzinfo=UTC)
_USER = 'usr_alice'
_OTHER = 'usr_bob'
_PROVIDER = 'mine'
_USER_SECRET = 'sk-user-secret-42'  # noqa: S105 - тестовый секрет
_APP_SECRET = 'sk-app-secret-42'  # noqa: S105 - тестовый секрет


class _AppCredentials:
    """Фейковый адаптер ключей app-соединений."""

    def __init__(self, values: dict[str, str]) -> None:
        self.values = values
        self.calls: list[str] = []

    def has_credential(self, connection: ProviderConnection) -> bool:
        self.calls.append(connection.provider_id)
        return bool(self.values.get(connection.provider_id))

    def resolve(self, connection: ProviderConnection) -> str | None:
        self.calls.append(connection.provider_id)
        return self.values.get(connection.provider_id)


def _app_connections() -> tuple[ProviderConnection, ...]:
    return (
        ProviderConnection(
            provider_id='alpha',
            source=ProviderSource.APP,
            label='Alpha',
            base_url='https://alpha.example/v1',
            protocol=LLMCompatibility.OPENAI_CHAT,
            default_model='m1',
            models=('m1', 'm2'),
            allowed_models=('m1', 'm2'),
            requires_api_key=True,
            credential_ref='ALPHA_API_KEY',
        ),
        ProviderConnection(
            provider_id='hidden',
            source=ProviderSource.APP,
            label='Hidden',
            base_url='https://hidden.example/v1',
            protocol=LLMCompatibility.OPENAI_CHAT,
            default_model='h1',
            models=('h1',),
            user_selectable=False,
        ),
        ProviderConnection(
            provider_id='local',
            source=ProviderSource.APP,
            label='Local',
            base_url='http://127.0.0.1:9000/v1',
            protocol=LLMCompatibility.OPENAI_CHAT,
            default_model='local-model',
            models=('local-model',),
            requires_api_key=False,
            no_auth=True,
        ),
    )


def _user_provider(*, enabled: bool = True, user_id: str = _USER, provider_id: str = _PROVIDER) -> UserLLMProvider:
    return UserLLMProvider(
        provider_id=provider_id,
        user_id=user_id,
        label='Mine',
        base_url='https://mine.example/v1',
        compatibility=LLMCompatibility.OPENAI_CHAT,
        default_model='model-a',
        models=('model-a', 'model-b'),
        enabled=enabled,
        created_at=_NOW,
        updated_at=_NOW,
    )


def _catalog(
    *,
    repo: InMemoryUserLLMProviderRepository | None = None,
    enabled: bool = True,
) -> ProviderCatalog:
    return ProviderCatalog(
        app_connections=_app_connections(),
        user_repository=repo,
        user_providers_enabled=enabled,
    )


async def _seed_user(
    *,
    enabled: bool = True,
    allowed_hosts: tuple[str, ...] = ('mine.example',),
    value: str = _USER_SECRET,
) -> tuple[InMemoryUserLLMProviderRepository, UserSecretsService]:
    repo = InMemoryUserLLMProviderRepository()
    await repo.create(_user_provider(enabled=enabled))
    secrets = build_test_secrets_service()
    await save_test_secret(
        secrets,
        _USER,
        scope=SecretScope.LLM_PROVIDER,
        binding_key=llm_provider_binding_key(_PROVIDER),
        value=value,
        allowed_hosts=allowed_hosts,
    )
    return repo, secrets


async def test_app_resolution_uses_catalog_policy_and_credential_boundary() -> None:
    """App-соединение разрешается по каталогу, ключ отдаётся только на границе клиента."""
    credentials = _AppCredentials({'alpha': _APP_SECRET})
    resolver = ModelResolver(catalog=_catalog(), app_credentials=credentials)

    resolved = await resolver.resolve(user_id=_USER, provider='alpha', model='m2')

    assert (resolved.provider_id, resolved.model) == ('alpha', 'm2')
    assert resolved.source is ProviderSource.APP
    assert resolved.protocol is LLMCompatibility.OPENAI_CHAT
    assert resolved.base_url == 'https://alpha.example/v1'
    assert _APP_SECRET not in repr(resolved)
    assert _APP_SECRET not in repr(resolved.connection)
    secret = await resolver.resolve_credential(resolved)
    assert secret is not None
    assert secret.reveal() == _APP_SECRET
    assert _APP_SECRET not in repr(secret)


async def test_app_resolution_rejects_not_allowed_and_hidden_without_fallback() -> None:
    """Запрещённая модель и скрытый провайдер дают типизированный отказ, не default."""
    resolver = ModelResolver(
        catalog=_catalog(),
        app_credentials=_AppCredentials({'alpha': _APP_SECRET}),
    )

    with pytest.raises(ModelNotAllowedError) as denied_model:
        await resolver.resolve(user_id=_USER, provider='alpha', model='m3')
    assert denied_model.value.code is ModelResolutionCode.MODEL_NOT_ALLOWED

    with pytest.raises(ModelForbiddenError) as hidden:
        await resolver.resolve(user_id=_USER, provider='hidden', model='h1')
    assert hidden.value.code is ModelResolutionCode.FORBIDDEN
    assert hidden.value.provider == 'hidden'

    with pytest.raises(UnknownModelProviderError):
        await resolver.resolve(user_id=_USER, provider='missing', model='m1')


async def test_internal_purpose_sees_only_app_connections() -> None:
    """internal-назначение видит app-соединения, включая невидимые пользователю, но не user."""
    repo, secrets = await _seed_user()
    resolver = ModelResolver(catalog=_catalog(repo=repo), secrets=secrets)

    hidden = await resolver.resolve(user_id=_USER, provider='hidden', model='h1', purpose=ModelPurpose.INTERNAL)
    assert hidden.source is ProviderSource.APP

    with pytest.raises(ModelForbiddenError, match='app-соединения'):
        await resolver.resolve(user_id=_USER, provider=_PROVIDER, model='model-a', purpose=ModelPurpose.INTERNAL)


async def test_app_missing_credential_is_typed() -> None:
    """Внешний app-endpoint без ключа даёт missing_credential без секрета."""
    resolver = ModelResolver(catalog=_catalog(), app_credentials=_AppCredentials({}))

    with pytest.raises(MissingModelCredentialError) as exc_info:
        await resolver.resolve(user_id=_USER, provider='alpha', model='m1')

    assert exc_info.value.code is ModelResolutionCode.MISSING_CREDENTIAL
    assert _APP_SECRET not in str(exc_info.value)


async def test_app_loopback_no_auth_resolves_without_credentials() -> None:
    """Loopback llama.cpp app-соединение не требует ключа и не идёт в SSRF-ограничение user."""
    resolver = ModelResolver(catalog=_catalog(), app_credentials=_AppCredentials({}))

    resolved = await resolver.resolve(user_id=_USER, provider='local', model='local-model')

    assert resolved.source is ProviderSource.APP
    assert resolved.no_auth is True
    assert await resolver.resolve_credential(resolved) is None


async def test_user_provider_owner_scope_and_model_allowlist() -> None:
    """Пользовательский провайдер owner-scoped; чужая модель не подменяется default."""
    repo, secrets = await _seed_user()
    resolver = ModelResolver(catalog=_catalog(repo=repo), secrets=secrets)

    resolved = await resolver.resolve(user_id=_USER, provider=_PROVIDER, model='model-b')
    assert (resolved.provider_id, resolved.model) == (_PROVIDER, 'model-b')
    assert resolved.source is ProviderSource.USER
    assert _USER_SECRET not in repr(resolved)
    credential = await resolver.resolve_credential(resolved)
    assert credential is not None
    assert credential.reveal() == _USER_SECRET

    with pytest.raises(UnknownModelProviderError, match='не найден'):
        await resolver.resolve(user_id=_OTHER, provider=_PROVIDER, model='model-a')

    with pytest.raises(ModelNotAllowedError, match='не разрешена'):
        await resolver.resolve(user_id=_USER, provider=_PROVIDER, model='model-c')


async def test_user_provider_disabled_policy_and_enabled_block_without_fallback() -> None:
    """Выключенная политика не читает владельца; выключенный провайдер — forbidden."""
    repo, secrets = await _seed_user()
    disabled_catalog = _catalog(repo=repo, enabled=False)
    disabled_resolver = ModelResolver(catalog=disabled_catalog, secrets=secrets)

    with pytest.raises(ModelForbiddenError, match='выключены'):
        await disabled_resolver.resolve(user_id=_USER, provider=_PROVIDER, model='model-a')

    await repo.update(replace(_user_provider(), enabled=False))
    resolver = ModelResolver(catalog=_catalog(repo=repo), secrets=secrets)
    with pytest.raises(ModelForbiddenError, match='выключен'):
        await resolver.resolve(user_id=_USER, provider=_PROVIDER, model='model-a')


async def test_user_provider_missing_revoked_and_egress_errors() -> None:
    """Отсутствующий/отозванный ключ и чужой egress-хост дают типизированные отказы."""
    repo, secrets = await _seed_user(allowed_hosts=('other.example',))
    resolver = ModelResolver(catalog=_catalog(repo=repo), secrets=secrets)

    with pytest.raises(ModelEgressError) as egress:
        await resolver.resolve(user_id=_USER, provider=_PROVIDER, model='model-a')
    assert egress.value.code is ModelResolutionCode.EGRESS
    assert _USER_SECRET not in str(egress.value)

    # Отдельный Vault без секрета — missing_credential.
    empty_vault = build_test_secrets_service()
    missing = ModelResolver(catalog=_catalog(repo=repo), secrets=empty_vault)
    with pytest.raises(MissingModelCredentialError):
        await missing.resolve(user_id=_USER, provider=_PROVIDER, model='model-a')

    # Отозванный секрет тоже не превращается в fallback.
    await secrets.revoke_by_binding(
        _USER,
        scope=SecretScope.LLM_PROVIDER,
        binding_key=llm_provider_binding_key(_PROVIDER),
    )
    with pytest.raises(MissingModelCredentialError):
        await resolver.resolve(user_id=_USER, provider=_PROVIDER, model='model-a')


async def test_user_provider_requires_secret_vault_for_key() -> None:
    """Без Secret Vault пользовательский провайдер с ключом не исполняется."""
    repo = InMemoryUserLLMProviderRepository()
    await repo.create(_user_provider())
    resolver = ModelResolver(catalog=_catalog(repo=repo), secrets=None)

    with pytest.raises(MissingModelCredentialError, match='Secret Vault'):
        await resolver.resolve(user_id=_USER, provider=_PROVIDER, model='model-a')


async def test_resolution_does_not_leak_credential_in_error_or_repr() -> None:
    """Ошибки разрешения и repr цели не содержат значения ключа."""
    repo, secrets = await _seed_user(value='sk-very-secret-value')
    resolver = ModelResolver(catalog=_catalog(repo=repo), secrets=secrets)
    resolved = await resolver.resolve(user_id=_USER, provider=_PROVIDER, model='model-a')
    credential = await resolver.resolve_credential(resolved)

    rendered = f'{resolved!r} {resolved.connection!r} {credential!r}'
    assert 'sk-very-secret-value' not in rendered
    with pytest.raises(ModelNotAllowedError) as exc_info:
        await resolver.resolve(user_id=_USER, provider=_PROVIDER, model='model-z')
    assert 'sk-very-secret-value' not in str(exc_info.value)


async def test_user_provider_unsafe_url_is_rejected_by_resolver_policy() -> None:
    """User-URL с loopback без allow_private отклоняется резолвером до сети."""
    repo = InMemoryUserLLMProviderRepository()
    unsafe = replace(
        _user_provider(),
        base_url='http://127.0.0.1:11434/v1',
        allow_private=False,
    )
    await repo.create(unsafe)
    resolver = ModelResolver(catalog=_catalog(repo=repo))

    with pytest.raises(ModelForbiddenError, match='сетевой политикой'):
        await resolver.resolve(user_id=_USER, provider=_PROVIDER, model='model-a')


def test_resolution_error_repr_hides_details() -> None:
    """`repr` ошибки содержит только код и безопасный контекст."""
    error = ModelNotAllowedError('модель запрещена', provider='p', model='m')

    assert 'ModelNotAllowedError' in repr(error)
    assert 'model_not_allowed' in repr(error)
    assert 'модель запрещена' not in repr(error)


def test_provider_connection_known_models_deduplicates() -> None:
    """Известные модели включают default первым и не дублируются."""
    connection: ProviderConnection = ProviderConnection(
        provider_id='p',
        source=ProviderSource.USER,
        label='P',
        base_url='https://p.example/v1',
        protocol=LLMCompatibility.OLLAMA,
        default_model='m1',
        models=('m1', 'm2', 'm2', ' '),
    )

    assert connection.known_models() == ('m1', 'm2')
    assert connection.credential_ref == ''
