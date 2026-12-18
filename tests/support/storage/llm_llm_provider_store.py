"""In-memory каталог пользовательских LLM-провайдеров."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from src.application.errors import NotFoundError

if TYPE_CHECKING:
    from src.domain.llm_provider import UserLLMProvider


@dataclass(slots=True)
class InMemoryUserLLMProviderRepository:
    """Провайдеры в памяти процесса (локальный режим и тесты)."""

    _providers: dict[tuple[str, str], UserLLMProvider] = field(default_factory=dict)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def list_for_user(self, *, user_id: str) -> list[UserLLMProvider]:
        """Вернуть провайдеров пользователя."""
        async with self._lock:
            items = [item for (owner, _), item in self._providers.items() if owner == user_id]
        items.sort(
            key=lambda item: item.updated_at.timestamp() if item.updated_at else 0.0,
            reverse=True,
        )
        return items

    async def get(self, *, user_id: str, provider_id: str) -> UserLLMProvider | None:
        """Вернуть провайдера владельца."""
        async with self._lock:
            return self._providers.get((user_id, provider_id))

    async def create(self, provider: UserLLMProvider) -> UserLLMProvider:
        """Сохранить провайдера."""
        async with self._lock:
            self._providers[(provider.user_id, provider.provider_id)] = provider
        return provider

    async def update(self, provider: UserLLMProvider) -> UserLLMProvider:
        """Обновить провайдера; отсутствующий чужой или удалённый — отказ."""
        async with self._lock:
            key = (provider.user_id, provider.provider_id)
            if key not in self._providers:
                raise NotFoundError('Провайдер не найден.')
            self._providers[key] = provider
        return provider

    async def delete(self, *, user_id: str, provider_id: str) -> bool:
        """Удалить провайдера."""
        async with self._lock:
            return self._providers.pop((user_id, provider_id), None) is not None


__all__ = [
    'InMemoryUserLLMProviderRepository',
]
