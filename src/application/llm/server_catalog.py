"""Каталог моделей серверного провайдера: кэш поверх ручки `/models`.

Провайдер задан стендом, поэтому ключ и адрес приходят из конфигурации, а не от
пользователя. Каталог кэширует модели и их capability-метаданные на `ttl_sec`:
селектор модели открывается при каждом входе в чат, и без кэша это был бы
лишний внешний запрос. Отказ провайдера не ломает выбор модели: показывается
модель по умолчанию, а причина остаётся в событии обновления.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from src.application.errors import SourceUnavailableError
from src.application.llm.dto import ModelDescriptor
from src.application.llm.ports import ModelDescriptorCatalogPort

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.llm.ports import ModelCatalogPort

__all__ = ['ServerProviderCatalog']


@dataclass(slots=True, repr=False)
class ServerProviderCatalog:
    """Кэширующий каталог моделей одного серверного провайдера."""

    port: ModelCatalogPort | ModelDescriptorCatalogPort
    base_url: str
    api_key: str
    label: str
    provider_id: str
    default_model: str = ''
    ttl_sec: float = 300.0
    clock: Callable[[], float] = time.monotonic
    _models: tuple[str, ...] = field(default=())
    _descriptors: tuple[ModelDescriptor, ...] = field(default=())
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

    def cached_descriptors(self) -> tuple[ModelDescriptor, ...]:
        """Дескрипторы моделей из кэша; до загрузки — модель по умолчанию."""
        if self._descriptors:
            return self._descriptors
        return (ModelDescriptor(id=self.default_model),) if self.default_model else ()

    def descriptor(self, model_id: str) -> ModelDescriptor | None:
        """Вернуть кэшированный дескриптор модели по id либо `None`."""
        cached = self.cached_descriptor(model_id)
        if cached is not None:
            return cached
        key = (model_id or '').strip()
        if key and key == self.default_model:
            return ModelDescriptor(id=key)
        return None

    def cached_descriptor(self, model_id: str) -> ModelDescriptor | None:
        """Вернуть только реально загруженный дескриптор, без placeholder модели по умолчанию."""
        key = (model_id or '').strip()
        if not key:
            return None
        for item in self._descriptors:
            if item.id == key:
                return item
        return None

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
        descriptors = await self._fetch_descriptors()
        self._fetched_at = self.clock()
        if descriptors:
            self._descriptors = descriptors
            self._models = tuple(item.id for item in descriptors)
        return self.cached()

    async def _fetch_descriptors(self) -> tuple[ModelDescriptor, ...]:
        """Получить дескрипторы у порта; старый порт отдаёт только id."""
        if isinstance(self.port, ModelDescriptorCatalogPort):
            raw = await self.port.list_descriptors(base_url=self.base_url, api_key=self.api_key)
            return _normalize_descriptors(raw)
        models = await self.port.list_models(base_url=self.base_url, api_key=self.api_key)
        return tuple(ModelDescriptor(id=item) for item in models if item)

    def __repr__(self) -> str:
        """Не раскрывать ключ провайдера в отладочном выводе."""
        return f'ServerProviderCatalog(label={self.label!r}, models={len(self._models)})'

    def _stale(self) -> bool:
        """Истёк ли срок кэша."""
        if self._fetched_at is None:
            return True
        return self.clock() - self._fetched_at >= self.ttl_sec


def _normalize_descriptors(raw: Any) -> tuple[ModelDescriptor, ...]:
    """Оставить валидные дескрипторы с уникальными id в исходном порядке."""
    if not isinstance(raw, tuple | list):
        return ()
    result: list[ModelDescriptor] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, ModelDescriptor):
            descriptor = item
        elif isinstance(item, str):
            descriptor = ModelDescriptor(id=item)
        else:
            continue
        model_id = descriptor.id.strip()
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        result.append(descriptor if model_id == descriptor.id else replace(descriptor, id=model_id))
    return tuple(result)
