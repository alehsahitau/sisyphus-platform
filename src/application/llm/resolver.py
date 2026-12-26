"""Единый резолвер выбора `(principal, provider_id, model, purpose)`.

Резолвер — единственная точка, где проверяются видимость соединения для
назначения/владельца, `user_selectable`, allowlist моделей, наличие ключа и
egress-граница пользовательского секрета. Ошибки типизированы кодами
`unknown_provider`/`forbidden`/`model_not_allowed`/`missing_credential`/`egress`
и не содержат значений ключей.

Значение ключа не входит в `ResolvedModel`: оно разрешается отдельно
(`resolve_credential`/`resolve_credential_sync`) на границе сборки клиента.
"""

from __future__ import annotations

import ipaddress
import logging
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from src.application.llm.catalog import ProviderCatalog, user_connection_from_provider
from src.application.llm.dto import ResolvedModel
from src.application.secrets.dto import SecretValue
from src.application.secrets.run_context import resolve_egress_secret
from src.domain.llm_provider import (
    PROVIDER_ID_PATTERN,
    LLMCompatibility,
    is_reserved_app_provider_id,
    validate_user_base_url,
)
from src.domain.llm_resolution import (
    MissingModelCredentialError,
    ModelEgressError,
    ModelForbiddenError,
    ModelNotAllowedError,
    ModelPurpose,
    ProviderConnection,
    ProviderSource,
    UnknownModelProviderError,
    validate_model_identifier,
)
from src.domain.secret_bindings import llm_provider_binding_key
from src.domain.secret_egress import SecretEgressViolationError, ensure_egress_allowed
from src.domain.secrets_vault import SecretScope, SecretVaultError

if TYPE_CHECKING:
    from src.application.llm.ports import AppLLMCredentialPort
    from src.application.secrets.service import UserSecretsService

__all__ = ['ModelResolver', 'requires_credential']

_log = logging.getLogger(__name__)


class ModelResolver:
    """Разрешение провайдера/модели по каталогу и политике владельца."""

    def __init__(
        self,
        *,
        catalog: ProviderCatalog,
        app_credentials: AppLLMCredentialPort | None = None,
        secrets: UserSecretsService | None = None,
    ) -> None:
        """Собрать резолвер поверх каталога и границ разрешения ключей.

        Args:
            catalog: Runtime-каталог app- и пользовательских соединений.
            app_credentials: Адаптер ключей app-соединений (env/secret-loader).
            secrets: Secret Vault для пользовательских ключей.
        """
        self._catalog = catalog
        self._app_credentials = app_credentials
        self._secrets = secrets

    @property
    def catalog(self) -> ProviderCatalog:
        """Каталог, по которому резолвится выбор."""
        return self._catalog

    async def resolve(
        self,
        *,
        user_id: str,
        provider: str,
        model: str = '',
        purpose: ModelPurpose | str = ModelPurpose.CHAT,
    ) -> ResolvedModel:
        """Разрешить соединение, модель и допустимость для владельца/назначения.

        Raises:
            UnknownModelProviderError: Провайдер не найден.
            ModelForbiddenError: Провайдер скрыт/выключен/запрещён политикой.
            ModelNotAllowedError: Модель не задана, невалидна или вне allowlist.
            MissingModelCredentialError: Нет активного ключа при требовании auth.
            ModelEgressError: Ключ владельца запрещён для хоста endpoint.
        """
        normalized_purpose = _normalize_purpose(purpose)
        provider_id = provider.strip().lower()
        app = self._catalog.app_connection(provider_id)
        if app is not None:
            return self._resolve_app(
                app,
                model=model,
                purpose=normalized_purpose,
            )
        if normalized_purpose is ModelPurpose.INTERNAL:
            raise ModelForbiddenError(
                'Внутреннее назначение видит только app-соединения.',
                provider=provider_id,
                model=model,
            )
        return await self._resolve_user(user_id=user_id, provider_id=provider_id, model=model)

    def resolve_internal(self, *, provider: str, model: str = '') -> ResolvedModel:
        """Синхронно разрешить app-соединение для внутреннего назначения.

        Используется сборкой decision models, где нужен только доверенный
        app-профиль оператора и нет principal пользователя.
        """
        provider_id = provider.strip().lower()
        app = self._catalog.app_connection(provider_id)
        if app is None:
            raise UnknownModelProviderError(
                f'Провайдер модели не найден: {provider_id!r}.',
                provider=provider_id,
                model=model,
            )
        return self._resolve_app(app, model=model, purpose=ModelPurpose.INTERNAL)

    async def resolve_credential(self, resolved: ResolvedModel) -> SecretValue | None:
        """Разрешить ключ на границе сборки клиента.

        Для app-источника ключ читается адаптером из профиля/env; для
        пользовательского — из Secret Vault с повторной проверкой владельца,
        отзыва и egress-хоста. Возвращаемое значение не логируется.
        """
        if not requires_credential(resolved.connection):
            return None
        if resolved.source is ProviderSource.APP:
            return self._resolve_app_credential_sync(resolved)
        if resolved.source is not ProviderSource.USER:
            return None
        if self._secrets is None:
            raise MissingModelCredentialError(
                'Не удалось собрать модель провайдера: Secret Vault недоступен.',
                provider=resolved.provider_id,
                model=resolved.model,
            )
        try:
            value = await resolve_egress_secret(
                user_id=resolved.user_id,
                scope=SecretScope.LLM_PROVIDER,
                binding_key=llm_provider_binding_key(resolved.provider_id),
                target_url=resolved.base_url,
                service=self._secrets,
            )
        except SecretEgressViolationError as exc:
            _log.warning(
                'ключ пользовательского провайдера не разрешён для egress',
                extra={
                    'user_id': resolved.user_id,
                    'provider': resolved.provider_id,
                    'code': 'provider_credential_egress_denied',
                    'error_type': type(exc).__name__,
                },
            )
            raise ModelEgressError(
                'Ключ провайдера не разрешён для указанного адреса.',
                provider=resolved.provider_id,
                model=resolved.model,
            ) from exc
        except (SecretVaultError, ValueError) as exc:
            _log.warning(
                'ключ пользовательского провайдера недоступен',
                extra={
                    'user_id': resolved.user_id,
                    'provider': resolved.provider_id,
                    'code': 'provider_credential_unavailable',
                    'error_type': type(exc).__name__,
                },
            )
            raise MissingModelCredentialError(
                'Не удалось собрать модель провайдера. Проверьте ключ и модель в настройках.',
                provider=resolved.provider_id,
                model=resolved.model,
            ) from exc
        return value

    def resolve_credential_sync(self, resolved: ResolvedModel) -> SecretValue | None:
        """Синхронно разрешить ключ app-соединения (decision classifier)."""
        if not requires_credential(resolved.connection):
            return None
        if resolved.source is not ProviderSource.APP:
            raise MissingModelCredentialError(
                'Ключ пользовательского провайдера разрешается асинхронно.',
                provider=resolved.provider_id,
                model=resolved.model,
            )
        return self._resolve_app_credential_sync(resolved)

    def _resolve_app_credential_sync(self, resolved: ResolvedModel) -> SecretValue | None:
        """Прочитать ключ app-соединения через адаптер на границе клиента."""
        if self._app_credentials is None:
            raise MissingModelCredentialError(
                'Не удалось собрать модель провайдера: адаптер ключа не настроен.',
                provider=resolved.provider_id,
                model=resolved.model,
            )
        raw = self._app_credentials.resolve(resolved.connection)
        if not raw:
            raise MissingModelCredentialError(
                'Не удалось собрать модель провайдера. Проверьте ключ и модель в настройках.',
                provider=resolved.provider_id,
                model=resolved.model,
            )
        return SecretValue(raw)

    def _resolve_app(
        self,
        connection: ProviderConnection,
        *,
        model: str,
        purpose: ModelPurpose,
    ) -> ResolvedModel:
        """Проверить app-соединение и вернуть разрешённую цель без секрета."""
        if not connection.enabled:
            raise ModelForbiddenError(
                'Провайдер выключен.',
                provider=connection.provider_id,
                model=model,
            )
        if purpose is not ModelPurpose.INTERNAL and not connection.user_selectable:
            raise ModelForbiddenError(
                f'Провайдер {connection.provider_id!r} скрыт из пользовательского выбора.',
                provider=connection.provider_id,
                model=model,
            )
        selected = self._select_model(connection, requested=model)
        if requires_credential(connection) and not self._app_credential_available(connection):
            raise MissingModelCredentialError(
                'Не удалось собрать модель провайдера. Проверьте ключ и модель в настройках.',
                provider=connection.provider_id,
                model=selected,
            )
        return ResolvedModel(
            provider_id=connection.provider_id,
            model=selected,
            source=ProviderSource.APP,
            protocol=connection.protocol,
            base_url=connection.base_url,
            connection=connection,
            purpose=purpose,
        )

    def _app_credential_available(self, connection: ProviderConnection) -> bool:
        """Проверить наличие ключа app-соединения без его раскрытия."""
        if self._app_credentials is None:
            return False
        return bool(self._app_credentials.has_credential(connection))

    async def _resolve_user(self, *, user_id: str, provider_id: str, model: str) -> ResolvedModel:
        """Разрешить пользовательского провайдера строго по владельцу."""
        actor = user_id.strip()
        if not actor:
            raise UnknownModelProviderError(
                'Не указан владелец пользовательского провайдера.',
                provider=provider_id,
                model=model,
            )
        if not self._catalog.user_providers_enabled:
            raise ModelForbiddenError(
                'Пользовательские провайдеры выключены.',
                provider=provider_id,
                model=model,
            )
        if provider_id and is_reserved_app_provider_id(provider_id):
            raise ModelForbiddenError(
                f'Идентификатор провайдера {provider_id!r} зарезервирован за app-соединением.',
                provider=provider_id,
                model=model,
            )
        if not provider_id or not PROVIDER_ID_PATTERN.match(provider_id):
            raise UnknownModelProviderError(
                f'Провайдер модели не найден: {provider_id!r}.',
                provider=provider_id,
                model=model,
            )
        entity = await self._catalog.get_user_provider(user_id=actor, provider_id=provider_id)
        if entity is None:
            raise UnknownModelProviderError(
                'Провайдер не найден.',
                provider=provider_id,
                model=model,
            )
        if not entity.enabled:
            raise ModelForbiddenError(
                'Провайдер выключен.',
                provider=provider_id,
                model=model,
            )
        try:
            validate_user_base_url(entity.base_url, allow_private=entity.allow_private)
        except ValueError as exc:
            _log.warning(
                'URL пользовательского провайдера отклонён сетевой политикой',
                extra={
                    'user_id': actor,
                    'provider': provider_id,
                    'code': 'provider_url_forbidden',
                    'error_type': type(exc).__name__,
                },
            )
            raise ModelForbiddenError(
                'Адрес пользовательского провайдера запрещён сетевой политикой.',
                provider=provider_id,
                model=model,
            ) from exc
        connection = user_connection_from_provider(entity)
        selected = self._select_model(connection, requested=model)
        await self._check_user_credential(
            user_id=actor,
            connection=connection,
            model=selected,
        )
        return ResolvedModel(
            provider_id=connection.provider_id,
            model=selected,
            source=ProviderSource.USER,
            protocol=connection.protocol,
            base_url=connection.base_url,
            connection=connection,
            purpose=ModelPurpose.CHAT,
            user_id=actor,
            user_provider=entity,
        )

    async def _check_user_credential(
        self,
        *,
        user_id: str,
        connection: ProviderConnection,
        model: str,
    ) -> None:
        """Проверить наличие активного ключа и egress до сборки клиента."""
        if not requires_credential(connection):
            return
        if self._secrets is None:
            raise MissingModelCredentialError(
                'Не удалось собрать модель провайдера: Secret Vault недоступен.',
                provider=connection.provider_id,
                model=model,
            )
        try:
            metadata = await self._secrets.get_active_metadata(
                user_id,
                scope=SecretScope.LLM_PROVIDER,
                binding_key=llm_provider_binding_key(connection.provider_id),
            )
        except (SecretVaultError, ValueError) as exc:
            _log.warning(
                'метаданные ключа пользовательского провайдера недоступны',
                extra={
                    'user_id': user_id,
                    'provider': connection.provider_id,
                    'code': 'provider_credential_metadata_unavailable',
                    'error_type': type(exc).__name__,
                },
            )
            raise MissingModelCredentialError(
                'Не удалось собрать модель провайдера. Проверьте ключ и модель в настройках.',
                provider=connection.provider_id,
                model=model,
            ) from exc
        if metadata is None or metadata.revoked_at is not None:
            raise MissingModelCredentialError(
                'Не удалось собрать модель провайдера. Проверьте ключ и модель в настройках.',
                provider=connection.provider_id,
                model=model,
            )
        try:
            ensure_egress_allowed(metadata.allowed_hosts, connection.base_url)
        except (SecretEgressViolationError, SecretVaultError, ValueError) as exc:
            _log.warning(
                'ключ пользовательского провайдера не разрешён для адреса',
                extra={
                    'user_id': user_id,
                    'provider': connection.provider_id,
                    'code': 'provider_credential_egress_denied',
                    'error_type': type(exc).__name__,
                },
            )
            raise ModelEgressError(
                'Ключ провайдера не разрешён для указанного адреса.',
                provider=connection.provider_id,
                model=model,
            ) from exc

    def _select_model(self, connection: ProviderConnection, *, requested: str) -> str:
        """Выбрать модель с учётом default и allowlist без молчаливой подмены."""
        selected = requested.strip() or connection.default_model.strip()
        if not selected:
            raise ModelNotAllowedError(
                'Не выбрана модель провайдера.',
                provider=connection.provider_id,
                model=requested,
            )
        try:
            normalized = validate_model_identifier(selected)
        except ValueError as exc:
            raise ModelNotAllowedError(
                str(exc),
                provider=connection.provider_id,
                model=requested,
            ) from exc
        if connection.allowed_models and normalized not in connection.allowed_models:
            raise ModelNotAllowedError(
                f'Модель {normalized!r} не разрешена для провайдера {connection.provider_id!r}.',
                provider=connection.provider_id,
                model=normalized,
            )
        return normalized


def requires_credential(connection: ProviderConnection) -> bool:
    """Требует ли соединение ключ с учётом явного no-auth/loopback."""
    if not connection.requires_api_key or connection.no_auth:
        return False
    if connection.source is ProviderSource.APP and connection.protocol is LLMCompatibility.OPENAI_CHAT:
        return not _is_loopback_url(connection.base_url)
    return not (connection.source is ProviderSource.APP and connection.protocol is LLMCompatibility.OLLAMA)


def _is_loopback_url(url: str) -> bool:
    """Проверить loopback-хост endpoint без сетевого резолва."""
    if not url.strip():
        return False
    host = (urlsplit(url.strip()).hostname or '').strip('[]').lower()
    if host in {'localhost', '127.0.0.1', '::1'}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        _log.debug('хост не является IP-адресом', extra={'code': 'llm_host_not_ip'})
        return False


def _normalize_purpose(value: ModelPurpose | str) -> ModelPurpose:
    """Нормализовать назначение разрешения; неизвестное — ошибка вызова."""
    if isinstance(value, ModelPurpose):
        return value
    try:
        return ModelPurpose(str(value).strip().lower())
    except ValueError as exc:
        raise ValueError(f'Неизвестное назначение разрешения модели: {value!r}') from exc
