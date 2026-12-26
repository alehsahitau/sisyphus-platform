"""Сценарии пользовательских LLM-провайдеров.

Границы:
    * ключ в команды не входит и в БД не пишется;
    * провайдер виден только владельцу;
    * URL и совместимость валидируются до сохранения;
    * лимит провайдеров не даёт превратить настройки в свалку.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from src.application.errors import InvalidCommandError, NotFoundError
from src.application.llm.capabilities import DEFAULT_REASONING_EFFORT, REASONING_EFFORT_ORDER
from src.application.llm.catalog import ProviderCatalog
from src.application.llm.dto import (
    AUTO_MODEL_ID,
    AddUserLLMProviderCommand,
    AppProviderView,
    DeleteUserLLMProviderCommand,
    ModelCapability,
    ModelOptionView,
    ServerProviderView,
    SetUserLLMProviderEnabledCommand,
    UserLLMProviderView,
)
from src.domain.llm_provider import (
    LLMCompatibility,
    UserLLMProvider,
    normalize_compatibility,
    validate_provider_id,
    validate_user_base_url,
)
from src.domain.llm_resolution import ModelPurpose, ProviderConnection, ProviderSource
from src.domain.secret_bindings import llm_provider_binding_key
from src.domain.secret_egress import secret_host_for_url
from src.domain.secrets_vault import SecretScope, SecretVaultError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from src.application.llm.ports import (
        ModelCapabilityResolverPort,
        UserLLMProbePort,
        UserLLMProviderRepositoryPort,
    )
    from src.application.llm.server_catalog import ServerProviderCatalog
    from src.application.secrets.dto import UserSecretMetadata
    from src.application.secrets.service import UserSecretsService

__all__ = ['UserLLMProviderPolicy', 'UserLLMProviderService']

_log = logging.getLogger(__name__)

#: Максимальная длина названия провайдера.
_MAX_LABEL_CHARS = 60

#: Идентификатор серверного провайдера стенда в селекторе (read-model).
_SERVER_PROVIDER_ID = 'server'

#: Максимальное число моделей в ручном списке.
_MAX_MODELS = 50

#: Максимальная длина идентификатора модели.
_MAX_MODEL_CHARS = 128


def _require_user(user_id: str) -> str:
    """Проверить непустой идентификатор владельца."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь провайдера.')
    return user_id.strip()


@dataclass(frozen=True, slots=True)
class UserLLMProviderPolicy:
    """Флаги и лимиты пользовательских провайдеров."""

    enabled: bool = True
    max_providers_per_user: int = 10


class UserLLMProviderService:
    """Каталог провайдеров пользователя."""

    def __init__(  # noqa: PLR0913 - явный DI зависимостей каталога
        self,
        *,
        repository: UserLLMProviderRepositoryPort,
        policy: UserLLMProviderPolicy | None = None,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
        builtin_models: Mapping[str, str] | None = None,
        probe: UserLLMProbePort | None = None,
        invalidate: Callable[[str], None] | None = None,
        server_catalog: ServerProviderCatalog | None = None,
        capability_resolver: ModelCapabilityResolverPort | None = None,
        secrets: UserSecretsService | None = None,
        auto_model_enabled: bool = False,
        catalog: ProviderCatalog | None = None,
    ) -> None:
        """Собрать сервис.

        Args:
            repository: Каталог провайдеров пользователя.
            policy: Флаги и лимиты.
            clock: Источник времени (тесты).
            id_factory: Генератор идентификаторов (тесты).
            builtin_models: Встроенные `provider -> model` для селектора.
            probe: Адаптер дешёвой проверки ключа.
            invalidate: Сброс кэша графов пользователя после изменения каталога.
            server_catalog: Серверный провайдер по умолчанию и его модели.
            capability_resolver: Резолвер метаданных модели для обогащения каталога
                (offline, без сетевых запросов на каждый вызов).
            secrets: Secret Vault service для ключей провайдеров; при `None`
                ключи не сохраняются и не разрешаются.
            auto_model_enabled: Добавлять ли синтетическую опцию auto-режима
                CognitiveGearshift; это свойство режима, а не пользовательских
                провайдеров.
            catalog: Единый runtime-каталог app- и пользовательских соединений;
                при `None` строится совместимый каталог из `builtin_models` и
                `server_catalog` (старые тесты/встраивания).
        """
        self._repository = repository
        self._policy = policy or UserLLMProviderPolicy()
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: uuid4().hex[:16])
        self._builtin_models: dict[str, str] = dict(builtin_models or {})
        self._probe = probe
        self._invalidate = invalidate
        self._server_catalog = server_catalog
        self._capability_resolver = capability_resolver
        self._secrets = secrets
        self._auto_model_enabled = auto_model_enabled
        self._catalog = catalog or self._build_legacy_catalog(
            builtin_models=self._builtin_models,
            server_catalog=server_catalog,
        )

    @property
    def provider_catalog(self) -> ProviderCatalog:
        """Вернуть единый каталог соединений, используемый сервисом и резолвером."""
        return self._catalog

    def _build_legacy_catalog(
        self,
        *,
        builtin_models: Mapping[str, str],
        server_catalog: ServerProviderCatalog | None,
    ) -> ProviderCatalog:
        """Построить каталог из старых аргументов конструктора."""
        server_id = (
            server_catalog.provider_id.strip().lower()
            if server_catalog is not None and server_catalog.enabled
            else _SERVER_PROVIDER_ID
        )
        connections: list[ProviderConnection] = []
        for name, model in builtin_models.items():
            provider_id = name.strip().lower()
            if server_catalog is not None and server_catalog.enabled and provider_id == server_id:
                continue
            protocol = LLMCompatibility.OLLAMA if provider_id == 'ollama' else LLMCompatibility.OPENAI_CHAT
            selected = model.strip()
            connections.append(
                ProviderConnection(
                    provider_id=provider_id,
                    source=ProviderSource.APP,
                    label=provider_id,
                    base_url='',
                    protocol=protocol,
                    default_model=selected,
                    models=(selected,) if selected else (),
                    requires_api_key=protocol is not LLMCompatibility.OLLAMA,
                    no_auth=protocol is LLMCompatibility.OLLAMA,
                )
            )
        if server_catalog is not None and server_catalog.enabled:
            connections.append(
                ProviderConnection(
                    provider_id=server_id,
                    source=ProviderSource.APP,
                    label=server_catalog.label,
                    base_url=server_catalog.base_url,
                    protocol=LLMCompatibility.OPENAI_CHAT,
                    default_model=server_catalog.default_model,
                    models=server_catalog.cached(),
                    requires_api_key=bool(server_catalog.api_key),
                    credential_ref='LLM_SERVER_PROVIDER__API_KEY',
                )
            )
        return ProviderCatalog(
            app_connections=tuple(connections),
            user_repository=self._repository,
            user_providers_enabled=self._policy.enabled,
            server_catalog=server_catalog,
        )

    @property
    def policy(self) -> UserLLMProviderPolicy:
        """Вернуть действующую политику."""
        return self._policy

    async def list_providers(self, *, user_id: str) -> list[UserLLMProviderView]:
        """Вернуть провайдеров пользователя с метаданными ключей Vault (без значений)."""
        actor = _require_user(user_id)
        providers = await self._repository.list_for_user(user_id=actor)
        metadata = await self._secret_metadata_by_binding(actor)
        return [
            _view(
                item,
                secret=metadata.get(llm_provider_binding_key(item.provider_id)),
            )
            for item in providers
        ]

    async def _secret_metadata_by_binding(self, user_id: str) -> dict[str, UserSecretMetadata]:
        """Прочитать метаданные ключей провайдеров одним owner-scoped запросом."""
        if self._secrets is None:
            return {}
        try:
            secrets = await self._secrets.list_secrets(user_id, include_revoked=False)
        except Exception as exc:  # noqa: BLE001 - каталог не должен падать из-за Vault
            _log.warning(
                'каталог: метаданные ключей провайдеров недоступны',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
            )
            return {}
        return {item.binding_key: item for item in secrets if item.scope is SecretScope.LLM_PROVIDER}

    async def catalog(self, *, user_id: str) -> list[ModelOptionView]:
        """Собрать модели для селектора: встроенные, пользовательские и провайдера стенда.

        Выключенная политика убирает пользовательские модели целиком: иначе
        сохранённый провайдер оставался бы выбираемым при запрете функции.
        Синтетическая опция `auto` добавляется при включённом CognitiveGearshift
        независимо от политики: это свойство серверного режима, а не
        пользовательского каталога. Метаданные обогащаются без сетевых запросов:
        для серверных моделей берётся кэш `/models`, для остальных — offline-резолвер
        (manual/profile).
        """
        actor = _require_user(user_id)
        connections = await self._catalog.list_connections(
            user_id=actor,
            purpose=ModelPurpose.CHAT,
        )
        server_id = (
            self._server_catalog.provider_id.strip().lower()
            if self._server_catalog is not None and self._server_catalog.enabled
            else _SERVER_PROVIDER_ID
        )
        app_builtin = [
            item for item in connections if item.source is ProviderSource.APP and item.provider_id != server_id
        ]
        user_connections = [item for item in connections if item.source is ProviderSource.USER and self._policy.enabled]
        server_connections = [
            item for item in connections if item.source is ProviderSource.APP and item.provider_id == server_id
        ]
        app_models: list[tuple[ProviderConnection, str]] = []
        seen_app_options: set[str] = set()
        for connection in app_builtin:
            for model in await self._catalog.models_for(connection):
                option_id = f'{connection.provider_id}:{model}'
                if option_id in seen_app_options:
                    continue
                seen_app_options.add(option_id)
                app_models.append((connection, model))
        # Capability для app-моделей может ходить в сеть с TTL-кэшем: собираем
        # все пары конкурентно, а результат укладываем в порядке каталога.
        options: list[ModelOptionView] = list(
            await asyncio.gather(
                *(
                    self._builtin_catalog_option(
                        provider=connection.provider_id,
                        model=model,
                        label=f'{connection.label} · {model}',
                    )
                    for connection, model in app_models
                )
            )
        )
        preferred_taken = False
        for connection in user_connections:
            for model in await self._catalog.models_for(connection):
                # Основная модель провайдера — подсказка для селектора чата:
                # явный выбор пользователя в чате её всё равно перекрывает.
                preferred = not preferred_taken and model == connection.default_model
                preferred_taken = preferred_taken or preferred
                options.append(
                    self._catalog_option(
                        provider=connection.provider_id,
                        model=model,
                        label=f'{connection.label} · {model}',
                        preferred=preferred,
                    )
                )
        for connection in server_connections:
            taken = {item.id for item in options}
            for model in await self._catalog.models_for(connection):
                if f'{connection.provider_id}:{model}' in taken:
                    continue
                # Модель провайдера стенда доступна всем: id собирается из имени
                # профиля и модели, иначе чат не соберёт её в рантайме.
                preferred = not preferred_taken and model == connection.default_model
                preferred_taken = preferred_taken or preferred
                live = self._server_live_capability(provider=connection.provider_id, model=model)
                options.append(
                    self._catalog_option(
                        provider=connection.provider_id,
                        model=model,
                        label=f'{connection.label} · {model}',
                        preferred=preferred,
                        live=live,
                    )
                )
        if self._auto_model_enabled and not any(item.id == AUTO_MODEL_ID for item in options):
            options.insert(0, _auto_catalog_option())
        return options

    async def available_app_providers(self, *, user_id: str) -> list[AppProviderView]:
        """Вернуть app-провайдеров установки, доступных пользователю для чата.

        Видимость совпадает с `purpose=chat`: выключенные соединения и
        `user_selectable=false` не попадают, модели ограничены allowlist
        соединения. Пользовательский репозиторий не читается: это read-model
        только app-соединений. Серверный провайдер стенда показывается
        отдельной карточкой настроек и сюда не входит. URL, ключи и ссылки на
        источники ключей в DTO отсутствуют.
        """
        _require_user(user_id)
        server_id = (
            self._server_catalog.provider_id.strip().lower()
            if self._server_catalog is not None and self._server_catalog.enabled
            else _SERVER_PROVIDER_ID
        )
        providers: list[AppProviderView] = []
        for connection in self._catalog.app_connections():
            if connection.source is not ProviderSource.APP:
                continue
            if not connection.enabled or not connection.user_selectable:
                continue
            if connection.provider_id == server_id:
                continue
            models = tuple(await self._catalog.models_for(connection))
            if not models:
                continue
            providers.append(
                AppProviderView(
                    provider_id=connection.provider_id,
                    label=connection.label or connection.provider_id,
                    default_model=connection.default_model,
                    models=models,
                )
            )
        return providers

    async def _builtin_catalog_option(
        self,
        *,
        provider: str,
        model: str,
        label: str,
    ) -> ModelOptionView:
        """Собрать опцию встроенной модели с live-метаданными по TTL-кэшу.

        Внешний пользовательский провайдер без ключа остаётся offline, а
        встроенные профили получают `/models`/`/api/show` через резолвер.
        """
        if not model.strip():
            capability = ModelCapability()
        else:
            capability = await self.resolve_capability(provider=provider, model=model)
        return ModelOptionView.from_capability(
            provider=provider,
            model=model,
            label=label,
            capability=capability,
        )

    def _catalog_option(
        self,
        *,
        provider: str,
        model: str,
        label: str,
        preferred: bool = False,
        live: ModelCapability | None = None,
    ) -> ModelOptionView:
        """Собрать опцию селектора с метаданными модели и безопасным fallback."""
        capability = self.resolve_capability_offline(provider=provider, model=model, live=live)
        return ModelOptionView.from_capability(
            provider=provider,
            model=model,
            label=label,
            preferred=preferred,
            capability=capability,
        )

    def _server_live_capability(self, *, provider: str, model: str) -> ModelCapability | None:
        """Вернуть capability модели серверного провайдера из кэша `/models`."""
        catalog = self._server_catalog
        if catalog is None or not catalog.enabled:
            return None
        if provider.strip().lower() != catalog.provider_id.strip().lower():
            return None
        descriptor = catalog.cached_descriptor(model)
        return descriptor.capability if descriptor is not None else None

    def resolve_capability_offline(
        self,
        *,
        provider: str,
        model: str,
        live: ModelCapability | None = None,
    ) -> ModelCapability:
        """Разрешить метаданные модели без сети (manual > live-кэш > profile)."""
        resolver = self._capability_resolver
        resolved_model = self._effective_model(provider=provider, model=model)
        if live is None:
            live = self._server_live_capability(provider=provider, model=resolved_model)
        if resolver is None:
            return live or ModelCapability()
        try:
            return resolver.resolve_offline(provider=provider, model=resolved_model, live=live)
        except Exception as exc:  # noqa: BLE001 - capability не должна ронять приём хода
            _log.warning(
                'каталог: capability модели не разрешена',
                extra={'provider': provider, 'model': resolved_model, 'error_type': type(exc).__name__},
            )
            return live or ModelCapability()

    async def resolve_capability(
        self,
        *,
        provider: str,
        model: str,
        live: ModelCapability | None = None,
        refresh: bool = False,
    ) -> ModelCapability:
        """Разрешить метаданные модели через единый резолвер (live с TTL-кэшем).

        Используется приёмом хода и runtime для проверки уровня reasoning по
        конкретной модели; сбой резолвера даёт неизвестные поля, а не отказ.
        """
        resolver = self._capability_resolver
        resolved_model = self._effective_model(provider=provider, model=model)
        if live is None:
            live = self._server_live_capability(provider=provider, model=resolved_model)
        if resolver is None:
            return live or ModelCapability()
        try:
            return await resolver.resolve(
                provider=provider,
                model=resolved_model,
                live=live,
                refresh=refresh,
            )
        except Exception as exc:  # noqa: BLE001 - capability не должна ронять приём хода
            _log.warning(
                'каталог: capability модели не разрешена',
                extra={'provider': provider, 'model': resolved_model, 'error_type': type(exc).__name__},
            )
            return live or ModelCapability()

    def _effective_model(self, *, provider: str, model: str) -> str:
        """Вернуть выбранную модель либо модель соединения по умолчанию."""
        selected = model.strip()
        if selected:
            return selected
        norm_provider = provider.strip().lower()
        connection = self._catalog.app_connection(norm_provider)
        if connection is not None and connection.default_model.strip():
            return connection.default_model.strip()
        if (
            self._server_catalog is not None
            and self._server_catalog.enabled
            and norm_provider == self._server_catalog.provider_id.strip().lower()
        ):
            return self._server_catalog.default_model.strip()
        return self._builtin_models.get(norm_provider, '').strip()

    def server_provider(self) -> ServerProviderView | None:
        """Вернуть серверного провайдера стенда и кэш его моделей.

        Поля берутся из того же runtime-каталога, что и выбор модели; сетевого
        запроса нет — настройки открываются на уже загруженных данных.
        """
        catalog = self._server_catalog
        if catalog is None or not catalog.enabled:
            return None
        connection = self._catalog.server_connection()
        if connection is None:
            return None
        return ServerProviderView(
            provider_id=connection.provider_id,
            label=connection.label,
            base_url=connection.base_url,
            default_model=connection.default_model,
            models=catalog.cached(),
        )

    async def server_models(self, *, refresh: bool = False) -> tuple[str, ...]:
        """Вернуть модели серверного провайдера; `refresh` идёт в `/models`.

        Raises:
            SourceUnavailableError: Провайдер недоступен при явном обновлении.
        """
        catalog = self._server_catalog
        if catalog is None or not catalog.enabled:
            return ()
        return await (catalog.refresh() if refresh else catalog.models())

    async def save_key(self, *, user_id: str, provider_id: str, api_key: str) -> None:
        """Сохранить ключ провайдера в Secret Vault (write-only, без возврата значения).

        Raises:
            NotFoundError: Провайдер не принадлежит пользователю.
            InvalidCommandError: Пустой ключ, Vault недоступен или KEK не настроен.
        """
        actor = _require_user(user_id)
        provider = await self._require_owned(actor, provider_id)
        value = api_key.strip() if isinstance(api_key, str) else ''
        if not value:
            raise InvalidCommandError('Ключ провайдера не может быть пустым.')
        if self._secrets is None:
            raise InvalidCommandError('Secret Vault недоступен в этой конфигурации.')
        try:
            host = secret_host_for_url(provider.base_url)
            await self._secrets.save_secret(
                actor,
                scope=SecretScope.LLM_PROVIDER,
                binding_key=llm_provider_binding_key(provider.provider_id),
                value=value,
                allowed_hosts=(host,),
            )
        except SecretVaultError as exc:
            _log.warning(
                'ключ провайдера не сохранён',
                extra={
                    'user_id': actor,
                    'provider_id': provider.provider_id,
                    'error_type': type(exc).__name__,
                },
            )
            raise InvalidCommandError('Не удалось сохранить ключ провайдера.') from exc
        self._invalidate_user(actor)

    async def clear_key(self, *, user_id: str, provider_id: str) -> bool:
        """Отозвать сохранённый ключ провайдера в Secret Vault.

        Raises:
            NotFoundError: Провайдер не принадлежит пользователю.
            InvalidCommandError: Secret Vault недоступен.
        """
        actor = _require_user(user_id)
        provider = await self._require_owned(actor, provider_id)
        if self._secrets is None:
            raise InvalidCommandError('Secret Vault недоступен в этой конфигурации.')
        try:
            revoked = await self._secrets.revoke_by_binding(
                actor,
                scope=SecretScope.LLM_PROVIDER,
                binding_key=llm_provider_binding_key(provider.provider_id),
            )
        except SecretVaultError as exc:
            _log.warning(
                'ключ провайдера не отозван',
                extra={
                    'user_id': actor,
                    'provider_id': provider.provider_id,
                    'error_type': type(exc).__name__,
                },
            )
            raise InvalidCommandError('Не удалось удалить ключ провайдера.') from exc
        if revoked:
            self._invalidate_user(actor)
        return revoked

    async def probe(self, *, user_id: str, provider_id: str) -> tuple[bool | None, str]:
        """Проверить сохранённый ключ провайдера; значение не покидает Vault.

        Ключ разрешается server-side по привязке владельца и egress-хосту
        `base_url`; при отсутствии/отзыве ключа сетевой probe не выполняется.

        Raises:
            NotFoundError: Провайдер не принадлежит пользователю.
            SecretEgressViolationError: Хост `base_url` не разрешён для секрета.
        """
        actor = _require_user(user_id)
        provider = await self._require_owned(actor, provider_id)
        if self._probe is None:
            return None, 'Проверка ключа недоступна в этой конфигурации.'
        api_key = ''
        if provider.compatibility.requires_api_key:
            if self._secrets is None:
                return False, 'missing_key'
            try:
                resolved = await self._secrets.resolve_for_binding(
                    actor,
                    scope=SecretScope.LLM_PROVIDER,
                    binding_key=llm_provider_binding_key(provider.provider_id),
                    target_url=provider.base_url,
                )
            except (SecretVaultError, ValueError) as exc:
                error_type = type(exc).__name__
                if error_type == 'SecretEgressViolationError':
                    raise
                _log.warning(
                    'probe: ключ провайдера недоступен',
                    extra={
                        'user_id': actor,
                        'provider_id': provider.provider_id,
                        'error_type': error_type,
                    },
                )
                return False, 'missing_key'
            api_key = resolved.reveal()
        return await self._probe.probe(provider, api_key=api_key)

    async def add(self, command: AddUserLLMProviderCommand) -> UserLLMProviderView:
        """Проверить и сохранить провайдера.

        Raises:
            InvalidCommandError: Выключено, невалидные поля, пустой владелец или лимит.
        """
        self._require_enabled()
        actor = _require_user(command.user_id)
        label = command.label.strip()
        if not label or len(label) > _MAX_LABEL_CHARS:
            raise InvalidCommandError(f'Название провайдера: 1–{_MAX_LABEL_CHARS} символов.')
        try:
            compatibility = normalize_compatibility(command.compatibility)
            base_url = validate_user_base_url(command.base_url, allow_private=command.allow_private)
        except ValueError as exc:
            raise InvalidCommandError(str(exc)) from exc
        models = _normalize_models(command.default_model, command.models)
        if not models:
            raise InvalidCommandError('Укажите хотя бы одну модель провайдера.')
        existing = await self._repository.list_for_user(user_id=actor)
        if len(existing) >= self._policy.max_providers_per_user:
            raise InvalidCommandError(f'Достигнут лимит провайдеров: {self._policy.max_providers_per_user}.')
        try:
            provider_id = validate_provider_id(str(self._id_factory()))
        except ValueError as exc:
            raise InvalidCommandError(str(exc)) from exc
        if self._catalog.is_reserved(provider_id):
            raise InvalidCommandError('Идентификатор провайдера зарезервирован за соединением установки.')
        now = self._clock()
        provider = UserLLMProvider(
            provider_id=provider_id,
            user_id=actor,
            label=label,
            base_url=base_url,
            compatibility=compatibility,
            default_model=models[0],
            models=models,
            allow_private=command.allow_private,
            enabled=True,
            created_at=now,
            updated_at=now,
        )
        stored = await self._repository.create(provider)
        _log.info(
            'пользовательский LLM-провайдер добавлен',
            extra={
                'provider_id': stored.provider_id,
                'compatibility': stored.compatibility.value,
                'user_id': actor,
            },
        )
        self._invalidate_user(actor)
        return _view(stored)

    async def set_enabled(self, command: SetUserLLMProviderEnabledCommand) -> UserLLMProviderView:
        """Включить или выключить провайдера.

        Raises:
            NotFoundError: Провайдер не принадлежит пользователю.
        """
        actor = _require_user(command.user_id)
        provider = await self._require_owned(actor, command.provider_id)
        updated = await self._repository.update(
            UserLLMProvider(
                provider_id=provider.provider_id,
                user_id=provider.user_id,
                label=provider.label,
                base_url=provider.base_url,
                compatibility=provider.compatibility,
                default_model=provider.default_model,
                models=provider.models,
                allow_private=provider.allow_private,
                enabled=command.enabled,
                created_at=provider.created_at,
                updated_at=self._clock(),
            )
        )
        self._invalidate_user(actor)
        return _view(updated)

    async def delete(self, command: DeleteUserLLMProviderCommand) -> None:
        """Удалить провайдера.

        Raises:
            NotFoundError: Провайдер не принадлежит пользователю.
        """
        actor = _require_user(command.user_id)
        deleted = await self._repository.delete(user_id=actor, provider_id=command.provider_id)
        if not deleted:
            raise NotFoundError('Провайдер не найден.')
        if self._secrets is not None:
            try:
                await self._secrets.revoke_by_binding(
                    actor,
                    scope=SecretScope.LLM_PROVIDER,
                    binding_key=llm_provider_binding_key(command.provider_id),
                )
            except Exception as exc:  # noqa: BLE001 - провайдер уже удалён, секрет чистим best-effort
                _log.error(
                    'секрет удалённого LLM-провайдера не отозван',
                    extra={
                        'user_id': actor,
                        'provider_id': command.provider_id,
                        'error_type': type(exc).__name__,
                        'code': 'provider_secret_revoke_failed',
                    },
                    exc_info=True,
                )
        _log.info(
            'пользовательский LLM-провайдер удалён',
            extra={'provider_id': command.provider_id, 'user_id': actor},
        )
        self._invalidate_user(actor)

    def _invalidate_user(self, user_id: str) -> None:
        """Сбросить кэш графов после изменения каталога провайдеров."""
        if self._invalidate is not None:
            self._invalidate(user_id)

    async def get_owned(self, *, user_id: str, provider_id: str) -> UserLLMProvider | None:
        """Вернуть провайдера, только если он принадлежит пользователю."""
        actor = _require_user(user_id)
        return await self._repository.get(user_id=actor, provider_id=provider_id)

    async def _require_owned(self, user_id: str, provider_id: str) -> UserLLMProvider:
        """Найти провайдера или поднять `NotFoundError`."""
        provider = await self.get_owned(user_id=user_id, provider_id=provider_id)
        if provider is None:
            raise NotFoundError('Провайдер не найден.')
        return provider

    def _require_enabled(self) -> None:
        """Проверить, что пользовательские провайдеры включены."""
        if not self._policy.enabled:
            raise InvalidCommandError('Пользовательские LLM-провайдеры выключены.')


def _auto_catalog_option() -> ModelOptionView:
    """Собрать синтетическую опцию auto-режима без ложных возможностей модели."""
    return ModelOptionView(
        id=AUTO_MODEL_ID,
        label=AUTO_MODEL_ID,
        preferred=False,
        brand='',
        context_window=None,
        vision=None,
        tools=None,
        reasoning_supported=True,
        reasoning_levels=tuple(level for level in REASONING_EFFORT_ORDER if level != DEFAULT_REASONING_EFFORT),
        reasoning_default=DEFAULT_REASONING_EFFORT,
        reasoning_toggle=False,
        reasoning_budget=None,
        reasoning_source='',
    )


def _normalize_models(default_model: str, models: tuple[str, ...]) -> tuple[str, ...]:
    """Нормализовать список моделей и поставить модель по умолчанию первой."""
    values = [default_model.strip(), *(item.strip() for item in models)]
    cleaned = [
        item
        for item in dict.fromkeys(values)
        if item and len(item) <= _MAX_MODEL_CHARS and all(char not in item for char in ' \t\r\n')
    ]
    return tuple(cleaned[:_MAX_MODELS])


def _view(provider: UserLLMProvider, *, secret: UserSecretMetadata | None = None) -> UserLLMProviderView:
    """Собрать безопасное представление с маской ключа из Vault."""
    configured = secret is not None and secret.revoked_at is None
    return UserLLMProviderView(
        provider_id=provider.provider_id,
        label=provider.label,
        base_url=provider.base_url,
        compatibility=provider.compatibility.value,
        default_model=provider.default_model,
        models=provider.model_choices(),
        allow_private=provider.allow_private,
        enabled=provider.enabled,
        requires_api_key=provider.requires_api_key,
        key_configured=configured,
        key_hint=secret.display_hint if configured and secret is not None else '',
        created_at=provider.created_at,
    )


__all__ = ['UserLLMProviderPolicy', 'UserLLMProviderService']
