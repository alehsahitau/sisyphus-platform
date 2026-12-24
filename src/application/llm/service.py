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
from src.application.llm.dto import (
    AddUserLLMProviderCommand,
    DeleteUserLLMProviderCommand,
    ModelCapability,
    ModelOptionView,
    ServerProviderView,
    SetUserLLMProviderEnabledCommand,
    UserLLMProviderView,
)
from src.domain.llm_provider import (
    UserLLMProvider,
    normalize_compatibility,
    validate_user_base_url,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from src.application.llm.ports import (
        ModelCapabilityResolverPort,
        UserLLMProbePort,
        UserLLMProviderRepositoryPort,
    )
    from src.application.llm.server_catalog import ServerProviderCatalog

__all__ = ['UserLLMProviderPolicy', 'UserLLMProviderService']

_log = logging.getLogger(__name__)

#: Максимальная длина названия провайдера.
_MAX_LABEL_CHARS = 60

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

    @property
    def policy(self) -> UserLLMProviderPolicy:
        """Вернуть действующую политику."""
        return self._policy

    async def list_providers(self, *, user_id: str) -> list[UserLLMProviderView]:
        """Вернуть провайдеров пользователя в порядке обновления."""
        actor = _require_user(user_id)
        providers = await self._repository.list_for_user(user_id=actor)
        return [_view(item) for item in providers]

    async def catalog(self, *, user_id: str) -> list[ModelOptionView]:
        """Собрать модели для селектора: встроенные, пользовательские и провайдера стенда.

        Выключенная политика убирает пользовательские модели целиком: иначе
        сохранённый провайдер оставался бы выбираемым при запрете функции.
        Метаданные обогащаются без сетевых запросов: для серверных моделей
        берётся кэш `/models`, для остальных — offline-резолвер (manual/profile).
        """
        actor = _require_user(user_id)
        options = list(
            await asyncio.gather(
                *(
                    self._builtin_catalog_option(provider=name, model=model, label=f'{name} · {model}')
                    for name, model in self._builtin_models.items()
                )
            )
        )
        if not self._policy.enabled:
            return options
        preferred_taken = False
        for provider in await self._repository.list_for_user(user_id=actor):
            if not provider.enabled:
                continue
            for model in provider.model_choices():
                # Основная модель провайдера — подсказка для селектора чата:
                # явный выбор пользователя в чате её всё равно перекрывает.
                preferred = not preferred_taken and model == provider.default_model
                preferred_taken = preferred_taken or preferred
                options.append(
                    self._catalog_option(
                        provider=provider.provider_id,
                        model=model,
                        label=f'{provider.label} · {model}',
                        preferred=preferred,
                    )
                )
        if self._server_catalog is not None and self._server_catalog.enabled:
            server = self._server_catalog
            taken = {item.id for item in options}
            for model in await server.models():
                if f'{server.provider_id}:{model}' in taken:
                    continue
                # Модель провайдера стенда доступна всем: id собирается из имени
                # профиля и модели, иначе чат не соберёт её в рантайме.
                preferred = not preferred_taken and model == server.default_model
                preferred_taken = preferred_taken or preferred
                descriptor = server.descriptor(model)
                live = descriptor.capability if descriptor is not None else None
                options.append(
                    self._catalog_option(
                        provider=server.provider_id,
                        model=model,
                        label=f'{server.label} · {model}',
                        preferred=preferred,
                        live=live,
                    )
                )
        return options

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
        """Вернуть выбранную модель либо модель профиля по умолчанию."""
        selected = model.strip()
        if selected:
            return selected
        norm_provider = provider.strip().lower()
        if (
            self._server_catalog is not None
            and self._server_catalog.enabled
            and norm_provider == self._server_catalog.provider_id.strip().lower()
        ):
            return self._server_catalog.default_model.strip()
        return self._builtin_models.get(norm_provider, '').strip()

    def server_provider(self) -> ServerProviderView | None:
        """Вернуть серверного провайдера стенда и кэш его моделей.

        Сетевого запроса нет: настройки открываются на том, что уже загружено.
        """
        catalog = self._server_catalog
        if catalog is None or not catalog.enabled:
            return None
        return ServerProviderView(
            provider_id=catalog.provider_id,
            label=catalog.label,
            base_url=catalog.base_url,
            default_model=catalog.default_model,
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

    async def probe(self, *, user_id: str, provider_id: str, api_key: str) -> tuple[bool | None, str]:
        """Проверить ключ провайдера, не раскрывая его наружу.

        Raises:
            NotFoundError: Провайдер не принадлежит пользователю.
        """
        actor = _require_user(user_id)
        provider = await self._require_owned(actor, provider_id)
        if self._probe is None:
            return None, 'Проверка ключа недоступна в этой конфигурации.'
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
        now = self._clock()
        provider = UserLLMProvider(
            provider_id=str(self._id_factory()),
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


def _normalize_models(default_model: str, models: tuple[str, ...]) -> tuple[str, ...]:
    """Нормализовать список моделей и поставить модель по умолчанию первой."""
    values = [default_model.strip(), *(item.strip() for item in models)]
    cleaned = [
        item
        for item in dict.fromkeys(values)
        if item and len(item) <= _MAX_MODEL_CHARS and all(char not in item for char in ' \t\r\n')
    ]
    return tuple(cleaned[:_MAX_MODELS])


def _view(provider: UserLLMProvider) -> UserLLMProviderView:
    """Собрать безопасное представление."""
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
        created_at=provider.created_at,
    )


__all__ = ['UserLLMProviderPolicy', 'UserLLMProviderService']
