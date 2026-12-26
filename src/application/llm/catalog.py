"""Единый runtime-каталог app- и пользовательских LLM-соединений.

`ProviderCatalog` — read-model без секретов: app-соединения приходят из
`LLMConfig` (типизированные профили, `custom.*`, `server_provider` как `server`),
пользовательские читаются owner-scoped из репозитория. Каталог применяет
политику видимости (`user_selectable`, глобальный флаг, `purpose=internal`) и
отдаёт модели для селектора и резолвера.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.domain.llm_provider import RESERVED_APP_PROVIDER_IDS, LLMCompatibility, UserLLMProvider
from src.domain.llm_resolution import ModelPurpose, ProviderConnection, ProviderSource

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.application.llm.ports import UserLLMProviderRepositoryPort
    from src.application.llm.server_catalog import ServerProviderCatalog

__all__ = ['ProviderCatalog', 'user_connection_from_provider']

#: Имя серверного провайдера стенда в каталоге и выборе модели.
_SERVER_PROVIDER_ID = 'server'


@dataclass(frozen=True, slots=True)
class _CatalogState:
    """Неизменяемый снимок политики каталога."""

    app_connections: tuple[ProviderConnection, ...]
    user_repository: UserLLMProviderRepositoryPort | None
    user_providers_enabled: bool
    server_catalog: ServerProviderCatalog | None


class ProviderCatalog:
    """Runtime read-model соединений и моделей без секретов."""

    def __init__(
        self,
        *,
        app_connections: Sequence[ProviderConnection] = (),
        user_repository: UserLLMProviderRepositoryPort | None = None,
        user_providers_enabled: bool = True,
        server_catalog: ServerProviderCatalog | None = None,
    ) -> None:
        """Собрать каталог из app-соединений и owner-scoped репозитория."""
        deduped: dict[str, ProviderConnection] = {}
        for connection in app_connections:
            normalized = ProviderConnection(
                provider_id=connection.provider_id.strip().lower(),
                source=ProviderSource.APP,
                label=connection.label.strip() or connection.provider_id.strip().lower(),
                base_url=connection.base_url.strip().rstrip('/'),
                protocol=connection.protocol,
                default_model=connection.default_model.strip(),
                models=tuple(dict.fromkeys(item.strip() for item in connection.models if item and item.strip())),
                allowed_models=tuple(
                    dict.fromkeys(item.strip() for item in connection.allowed_models if item and item.strip())
                ),
                user_selectable=connection.user_selectable,
                enabled=connection.enabled,
                requires_api_key=connection.requires_api_key,
                allow_private=connection.allow_private,
                no_auth=connection.no_auth,
                credential_ref=connection.credential_ref.strip(),
            )
            if normalized.provider_id:
                deduped[normalized.provider_id] = normalized
        self._state = _CatalogState(
            app_connections=tuple(deduped.values()),
            user_repository=user_repository,
            user_providers_enabled=bool(user_providers_enabled),
            server_catalog=server_catalog,
        )

    @property
    def user_providers_enabled(self) -> bool:
        """Разрешены ли пользовательские провайдеры глобальным флагом."""
        return self._state.user_providers_enabled

    @property
    def server_catalog(self) -> ServerProviderCatalog | None:
        """Каталог `/models` серверного провайдера (если подключён)."""
        return self._state.server_catalog

    def app_connections(self) -> tuple[ProviderConnection, ...]:
        """Вернуть все app-соединения в порядке конфигурации."""
        return self._state.app_connections

    def app_connection(self, provider_id: str) -> ProviderConnection | None:
        """Найти app-соединение по идентификатору."""
        key = provider_id.strip().lower()
        for connection in self._state.app_connections:
            if connection.provider_id == key:
                return connection
        return None

    def reserved_provider_ids(self) -> frozenset[str]:
        """Вернуть зарезервированные за app-соединениями идентификаторы."""
        return frozenset(RESERVED_APP_PROVIDER_IDS) | frozenset(
            item.provider_id for item in self._state.app_connections
        )

    def is_reserved(self, provider_id: str) -> bool:
        """Занят ли идентификатор app-соединением или его алиасом."""
        return provider_id.strip().lower() in self.reserved_provider_ids()

    async def get_user_provider(self, *, user_id: str, provider_id: str) -> UserLLMProvider | None:
        """Прочитать пользовательского провайдера с owner-scoped проверкой.

        При выключенной политике репозиторий не читается вовсе.
        """
        repo = self._state.user_repository
        actor = user_id.strip()
        key = provider_id.strip().lower()
        if repo is None or not self._state.user_providers_enabled or not actor or not key:
            return None
        provider = await repo.get(user_id=actor, provider_id=key)
        if provider is None or provider.user_id != actor:
            return None
        return provider

    async def list_connections(
        self,
        *,
        user_id: str,
        purpose: ModelPurpose | str = ModelPurpose.CHAT,
        include_disabled: bool = False,
    ) -> tuple[ProviderConnection, ...]:
        """Вернуть соединения, видимые для назначения и владельца.

        `purpose=internal` видит только app-соединения; пользовательские
        соединения всегда owner-scoped и отсекаются глобальным флагом.
        """
        normalized_purpose = str(purpose).strip().lower()
        connections: list[ProviderConnection] = []
        for connection in self._state.app_connections:
            if not connection.enabled:
                if include_disabled:
                    connections.append(connection)
                continue
            if normalized_purpose != ModelPurpose.INTERNAL.value and not connection.user_selectable:
                continue
            connections.append(connection)
        if normalized_purpose == ModelPurpose.INTERNAL.value:
            return tuple(connections)
        connections.extend(await self._user_connections(user_id=user_id, include_disabled=include_disabled))
        return tuple(connections)

    async def _user_connections(
        self,
        *,
        user_id: str,
        include_disabled: bool,
    ) -> list[ProviderConnection]:
        """Вернуть owner-scoped пользовательские соединения по политике."""
        if not self._state.user_providers_enabled:
            return []
        repo = self._state.user_repository
        actor = user_id.strip()
        if repo is None or not actor:
            return []
        result: list[ProviderConnection] = []
        for provider in await repo.list_for_user(user_id=actor):
            if provider.user_id != actor:
                continue
            if not provider.enabled and not include_disabled:
                continue
            result.append(user_connection_from_provider(provider))
        return result

    async def models_for(self, connection: ProviderConnection) -> tuple[str, ...]:
        """Вернуть модели соединения; для `server` — из кэша `/models`."""
        server_catalog = self._state.server_catalog
        if (
            server_catalog is not None
            and server_catalog.enabled
            and connection.provider_id == server_catalog.provider_id.strip().lower()
        ):
            models = await server_catalog.models()
            if models:
                return models
            if connection.default_model:
                return (connection.default_model,)
        models = connection.known_models()
        if connection.allowed_models:
            allowed = set(connection.allowed_models)
            filtered = tuple(item for item in models if item in allowed)
            return filtered or connection.allowed_models
        return models

    def server_connection(self) -> ProviderConnection | None:
        """Вернуть app-соединение серверного провайдера стенда."""
        connection = self.app_connection(_SERVER_PROVIDER_ID)
        if connection is not None:
            return connection
        server_catalog = self._state.server_catalog
        if server_catalog is None or not server_catalog.enabled:
            return None
        return ProviderConnection(
            provider_id=server_catalog.provider_id,
            source=ProviderSource.APP,
            label=server_catalog.label,
            base_url=server_catalog.base_url,
            protocol=LLMCompatibility.OPENAI_CHAT,
            default_model=server_catalog.default_model,
            models=server_catalog.cached(),
            requires_api_key=bool(server_catalog.api_key),
            credential_ref='LLM_SERVER_PROVIDER__API_KEY',
        )


def user_connection_from_provider(provider: UserLLMProvider) -> ProviderConnection:
    """Преобразовать доменного пользовательского провайдера в read-model."""
    from src.domain.secret_bindings import llm_provider_binding_key  # noqa: PLC0415 - доменная привязка

    models = provider.model_choices()
    return ProviderConnection(
        provider_id=provider.provider_id,
        source=ProviderSource.USER,
        label=provider.label,
        base_url=provider.base_url,
        protocol=provider.compatibility,
        default_model=provider.default_model,
        models=models,
        allowed_models=models,
        user_selectable=True,
        enabled=provider.enabled,
        requires_api_key=provider.requires_api_key,
        allow_private=provider.allow_private,
        no_auth=not provider.requires_api_key,
        credential_ref=llm_provider_binding_key(provider.provider_id),
    )
