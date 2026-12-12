"""Порт хранения пользовательских LLM-провайдеров."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from src.domain.llm_provider import UserLLMProvider

__all__ = ['ModelCatalogPort', 'UserLLMProbePort', 'UserLLMProviderRepositoryPort']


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
