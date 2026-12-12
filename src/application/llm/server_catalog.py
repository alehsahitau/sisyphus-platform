"""Каталог моделей серверного провайдера: кэш поверх ручки `/models`.

Провайдер задан стендом, поэтому ключ и адрес приходят из конфигурации, а не от
пользователя. Каталог кэшируется на `ttl_sec`: селектор модели открывается при
каждом входе в чат, и без кэша это был бы лишний внешний запрос. Отказ провайдера
не ломает выбор модели: показывается модель по умолчанию, а причина остаётся в
событии обновления.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from src.application.errors import SourceUnavailableError

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.llm.ports import ModelCatalogPort

__all__ = ['ServerProviderCatalog']


@dataclass(slots=True, repr=False)
class ServerProviderCatalog:
    """Кэширующий каталог моделей одного серверного провайдера."""

    port: ModelCatalogPort
    base_url: str
    api_key: str
    label: str
    provider_id: str
    default_model: str = ''
    ttl_sec: float = 300.0
    clock: Callable[[], float] = time.monotonic
    _models: tuple[str, ...] = field(default=())
    _fetched_at: float | None = None

    @property
    def enabled(self) -> bool:
        """Настроен ли серверный провайдер."""
        return bool(self.base_url)

    def cached(self) -> tuple[str, ...]:
        """Модели из кэша либо модель по умолчанию."""
        if self._models:
            return self._models
        return (self.default_model,) if self.default_model else ()

    async def models(self) -> tuple[str, ...]:
        """Вернуть модели, обновив кэш только при необходимости.

        Отказ провайдера не пробрасывается: селектор модели не должен падать
        из-за недоступного каталога.
        """
        if not self.enabled:
            return ()
        # TTL считается от факта успешного запроса, а не от непустого списка:
        # провайдер без моделей не должен опрашиваться на каждое открытие.
        if self._fetched_at is not None and not self._stale():
            return self.cached()
        try:
            return await self.refresh()
        except SourceUnavailableError:
            return self.cached()

    async def refresh(self) -> tuple[str, ...]:
        """Запросить каталог у провайдера и обновить кэш.

        Raises:
            SourceUnavailableError: Провайдер недоступен или ответил отказом.
        """
        if not self.enabled:
            return ()
        models = await self.port.list_models(base_url=self.base_url, api_key=self.api_key)
        self._fetched_at = self.clock()
        if models:
            self._models = models
        return self.cached()

    def __repr__(self) -> str:
        """Не раскрывать ключ провайдера в отладочном выводе."""
        return f'ServerProviderCatalog(label={self.label!r}, models={len(self._models)})'

    def _stale(self) -> bool:
        """Истёк ли срок кэша."""
        if self._fetched_at is None:
            return True
        return self.clock() - self._fetched_at >= self.ttl_sec
