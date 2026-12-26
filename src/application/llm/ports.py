"""Порты пользовательских LLM-провайдеров, каталога моделей и capability."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from src.application.llm.dto import ModelCapability, ModelDescriptor
    from src.domain.llm_provider import UserLLMProvider
    from src.domain.llm_resolution import ProviderConnection

__all__ = [
    'AppLLMCredentialPort',
    'ModelCapabilityResolverPort',
    'ModelCatalogPort',
    'ModelDescriptorCatalogPort',
    'UserLLMProbePort',
    'UserLLMProviderRepositoryPort',
]


@runtime_checkable
class AppLLMCredentialPort(Protocol):
    """Разрешение ключа app-соединения без утечки значения в каталог/логи."""

    def has_credential(self, connection: ProviderConnection) -> bool:
        """Есть ли у app-соединения непустой ключ доступа."""
        ...

    def resolve(self, connection: ProviderConnection) -> str | None:
        """Вернуть ключ только на границе сборки клиента либо `None`."""
        ...


@runtime_checkable
class UserLLMProbePort(Protocol):
    """Дешёвая проверка ключа пользовательского провайдера."""

    async def probe(self, provider: UserLLMProvider, *, api_key: str) -> tuple[bool | None, str]:
        """Вернуть `(доступен, пояснение)`; `None` — проверить без платного запроса нельзя."""
        ...


@runtime_checkable
class UserLLMProviderRepositoryPort(Protocol):
    """Каталог провайдеров без секретов."""

    async def list_for_user(self, *, user_id: str) -> list[UserLLMProvider]:
        """Вернуть провайдеров пользователя."""
        ...

    async def get(self, *, user_id: str, provider_id: str) -> UserLLMProvider | None:
        """Вернуть провайдера, только если он принадлежит пользователю."""
        ...

    async def create(self, provider: UserLLMProvider) -> UserLLMProvider:
        """Сохранить нового провайдера."""
        ...

    async def update(self, provider: UserLLMProvider) -> UserLLMProvider:
        """Обновить настройки провайдера."""
        ...

    async def delete(self, *, user_id: str, provider_id: str) -> bool:
        """Удалить провайдера; `False`, если его не было."""
        ...


@runtime_checkable
class ModelCatalogPort(Protocol):
    """Каталог моделей OpenAI-совместимого провайдера: `GET {base_url}/models`."""

    async def list_models(self, *, base_url: str, api_key: str) -> tuple[str, ...]:
        """Вернуть идентификаторы моделей провайдера.

        Raises:
            SourceUnavailableError: Провайдер недоступен или ответил отказом;
                `details['critical']` — `True`, если ключ или доступ отклонены.
        """
        ...


@runtime_checkable
class ModelDescriptorCatalogPort(Protocol):
    """Каталог моделей с capability-метаданными (расширение `ModelCatalogPort`)."""

    async def list_descriptors(self, *, base_url: str, api_key: str) -> tuple[ModelDescriptor, ...]:
        """Вернуть модели провайдера с разобранными метаданными.

        Raises:
            SourceUnavailableError: Провайдер недоступен или ответил отказом.
        """
        ...


@runtime_checkable
class ModelCapabilityResolverPort(Protocol):
    """Единый резолвер возможностей модели: manual > live API > profile > unknown."""

    def resolve_offline(
        self,
        *,
        provider: str,
        model: str,
        live: ModelCapability | None = None,
    ) -> ModelCapability:
        """Разрешить capability без сети; `live` — заранее полученные метаданные."""
        ...

    async def resolve(
        self,
        *,
        provider: str,
        model: str,
        live: ModelCapability | None = None,
        refresh: bool = False,
    ) -> ModelCapability:
        """Разрешить capability с live-скаутингом и TTL-кэшем."""
        ...

    def resolve_cached(self, *, provider: str, model: str) -> ModelCapability | None:
        """Вернуть свежее закэшированное значение без сети либо `None`."""
        ...
