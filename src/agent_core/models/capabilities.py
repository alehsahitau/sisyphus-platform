"""Скаутинг возможностей моделей с TTL/LRU-кэшем.

Публичный API разрешения capability: `ReasoningCapabilityService.resolve`
(manual > live API > model.profile > unknown), `resolve_offline` (без сети,
live можно передать из кэша каталога) и `resolve_cached` (свежее значение
кэша). Парсеры и нормализованная модель живут в `models.metadata` и
реэкспортируются здесь для существующих импортов.
"""

from __future__ import annotations

import os
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

import httpx

from src.agent_core.models.identity import get_model_identifier
from src.agent_core.models.metadata import (
    CapabilitySource,
    ReasoningCapability,
    capability_supports_level,
    merge_capabilities,
    parse_anthropic_models,
    parse_capability_section,
    parse_deepseek_models,
    parse_langchain_profile,
    parse_ollama_show,
    parse_openai_compatible_item,
    parse_openai_compatible_models,
)
from src.agent_core.models.settings import (
    ApiProviderProfile,
    LLMConfig,
    ProviderKind,
    ReasoningCapabilitySection,
    api_key_env_var,
    default_base_url,
)
from src.infrastructure.http import create_async_http_factory
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from langchain_core.language_models import BaseChatModel

__all__ = [
    'CapabilitySource',
    'ReasoningCapability',
    'ReasoningCapabilityService',
    'capability_supports_level',
    'merge_capabilities',
    'model_identifier',
    'parse_anthropic_models',
    'parse_capability_section',
    'parse_deepseek_models',
    'parse_langchain_profile',
    'parse_ollama_show',
    'parse_openai_compatible_item',
    'parse_openai_compatible_models',
    'static_capability',
]

_log = get_logger(__name__)

#: Предел записей capability-кэша: сервис живёт весь процесс.
_DEFAULT_CACHE_MAX_ENTRIES = 256


def model_identifier(model: BaseChatModel) -> str:
    """Вернуть идентификатор модели для поиска в capability-каталоге."""
    return get_model_identifier(model) or type(model).__name__


def static_capability(
    config: LLMConfig,
    model: BaseChatModel,
    *,
    provider_hint: str | None = None,
) -> ReasoningCapability | None:
    """Разрешить capability без сети: manual override или `model.profile`.

    Используется middleware на горячем пути: live-скаутинг сюда не ходит.
    Профиль без reasoning-данных (только `max_input_tokens`) возвращает `None`,
    чтобы не менять поведение локальной Ollama по умолчанию.
    """
    model_id = model_identifier(model)
    manual: ReasoningCapabilitySection | None = None
    if provider_hint:
        manual = config.capability_override(provider_hint, model_id)
    if manual is None:
        manual = _capability_override_by_model(config, model_id)
    if manual is not None:
        parsed = parse_capability_section(manual, source='manual', source_ref='config')
        if parsed.reasoning_known:
            return parsed
    profile = parse_langchain_profile(
        getattr(model, 'profile', None),
        source_ref=f'langchain:{model_id}',
    )
    if profile is None or not profile.reasoning_known:
        return None
    return profile


def _capability_override_by_model(
    config: LLMConfig,
    model_id: str,
) -> ReasoningCapabilitySection | None:
    """Найти manual override по модели, если он ровно один."""
    matches = [section for key, section in config.capabilities.items() if key.partition(':')[2] == model_id]
    return matches[0] if len(matches) == 1 else None


class ReasoningCapabilityService:
    """Read-only сервис capability-данных с TTL/LRU-кэшем.

    Публичный API для каталога, runtime и accept:

    * `async resolve(provider, model, *, model_instance=None, refresh=False)` —
      полная цепочка manual > live API > `model.profile` > unknown с кэшем;
    * `resolve_offline(provider, model, *, model_instance=None, live=None)` —
      та же цепочка без сети (live можно передать из кэша каталога);
    * `resolve_cached(provider, model)` — свежее значение кэша либо `None`.
    """

    def __init__(
        self,
        config: LLMConfig | None = None,
        *,
        timeout_sec: float = 5.0,
        ttl_sec: float = 300.0,
        cache_max_entries: int = _DEFAULT_CACHE_MAX_ENTRIES,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Собрать сервис.

        Args:
            config: Конфигурация LLM; при `None` загружается `LLMConfig.load()`.
            timeout_sec: Таймаут одного запроса.
            ttl_sec: Время жизни записи кэша.
            cache_max_entries: Предел числа записей кэша.
            transport: httpx-транспорт для тестов.
        """
        self._config = config or LLMConfig.load()
        self._timeout = timeout_sec
        self._ttl = ttl_sec
        self._transport = transport
        self._cache_max_entries = max(1, cache_max_entries)
        self._cache: OrderedDict[tuple[str, str], tuple[float, ReasoningCapability]] = OrderedDict()

    @property
    def config(self) -> LLMConfig:
        """Конфиг, по которому резолвятся capability."""
        return self._config

    def clear_cache(self) -> None:
        """Сбросить кэш (тесты и перезагрузка конфига)."""
        self._cache.clear()

    def resolve_cached(self, provider: str, model: str) -> ReasoningCapability | None:
        """Вернуть свежее значение TTL-кэша без сети либо `None`."""
        key = (provider.strip().lower(), model.strip())
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires_at, cached = entry
        if expires_at > time.monotonic():
            self._cache.move_to_end(key)
            return cached
        del self._cache[key]
        return None

    def resolve_offline(
        self,
        provider: str,
        model: str,
        *,
        model_instance: BaseChatModel | None = None,
        live: ReasoningCapability | None = None,
    ) -> ReasoningCapability:
        """Разрешить capability без сети: manual > live (если передан) > profile.

        Args:
            provider: Имя профиля провайдера.
            model: Идентификатор модели.
            model_instance: Готовая модель, если её `profile` доступен.
            live: Ранее полученные live-метаданные (например, из кэша `/models`).

        Returns:
            `ReasoningCapability`; при отсутствии данных — `unknown()`.
        """
        norm_provider = provider.strip().lower()
        norm_model = model.strip()
        manual_section = self._config.capability_override(norm_provider, norm_model)
        manual = (
            parse_capability_section(manual_section, source='manual', source_ref='config')
            if manual_section is not None
            else None
        )
        if live is None:
            live = self.resolve_cached(norm_provider, norm_model)
        profile = parse_langchain_profile(
            getattr(model_instance, 'profile', None),
            source_ref=f'langchain:{norm_provider}:{norm_model}',
        )
        return merge_capabilities(manual, live, profile)

    async def resolve(
        self,
        provider: str,
        model: str,
        *,
        model_instance: BaseChatModel | None = None,
        refresh: bool = False,
    ) -> ReasoningCapability:
        """Разрешить capability по цепочке manual > live API > model.profile.

        Args:
            provider: Имя профиля провайдера.
            model: Идентификатор модели.
            model_instance: Готовая модель, если её `profile` доступен.
            refresh: Игнорировать кэш.

        Returns:
            `ReasoningCapability`; при отсутствии данных — `unknown()`.
        """
        norm_provider = provider.strip().lower()
        norm_model = model.strip()
        key = (norm_provider, norm_model)
        now = time.monotonic()
        if not refresh and key in self._cache:
            expires_at, cached = self._cache[key]
            if expires_at > now:
                self._cache.move_to_end(key)
                return cached
            del self._cache[key]

        capability = await self._resolve_uncached(norm_provider, norm_model, model_instance=model_instance)
        completed = time.monotonic()
        self._evict_expired(completed)
        self._cache[key] = (completed + self._ttl, capability)
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_max_entries:
            self._cache.popitem(last=False)
        return capability

    def _evict_expired(self, now: float) -> None:
        """Убрать записи кэша с истёкшим TTL, чтобы они не вытесняли свежие."""
        expired = [key for key, (expires_at, _) in self._cache.items() if expires_at <= now]
        for key in expired:
            del self._cache[key]

    async def _resolve_uncached(
        self,
        provider: str,
        model: str,
        *,
        model_instance: BaseChatModel | None,
    ) -> ReasoningCapability:
        """Выполнить разрешение без кэша."""
        profile_capability = parse_langchain_profile(
            getattr(model_instance, 'profile', None),
            source_ref=f'langchain:{provider}:{model}',
        )
        manual = self._config.capability_override(provider, model)
        if manual is not None:
            # Ручная секция — авторитетная политика оператора: live API не
            # опрашивается, отсутствующие поля добираются из model.profile.
            manual_capability = parse_capability_section(manual, source='manual', source_ref='config')
            return merge_capabilities(manual_capability, profile_capability)

        try:
            profile = self._config.profile(provider)
        except Exception as exc:  # noqa: BLE001 - диагностика не должна падать на неизвестном профиле
            _log.warning(
                'capability: профиль провайдера не разрешён',
                extra={'provider': provider, 'model': model, 'error_type': type(exc).__name__},
            )
            return merge_capabilities(profile_capability)

        live = await self._live(model, profile)
        return merge_capabilities(live, profile_capability)

    async def _live(self, model: str, profile: Any) -> ReasoningCapability | None:
        """Запросить capability у провайдера, если у него есть endpoint."""
        kind = profile.provider_kind
        base_url = getattr(profile, 'base_url', None) or default_base_url(kind)
        if not base_url:
            return None

        headers = self._headers(profile)
        if kind is ProviderKind.OLLAMA:
            return await self._request(
                'POST',
                f'{base_url.rstrip("/")}/api/show',
                headers=headers,
                json={'model': model},
                parser=lambda payload: parse_ollama_show(payload, source_ref=f'{base_url}/api/show'),
            )
        if kind is ProviderKind.DEEPSEEK:
            return await self._request(
                'GET',
                f'{base_url.rstrip("/")}/models',
                headers=headers,
                parser=lambda payload: parse_deepseek_models(payload, model=model, source_ref=f'{base_url}/models'),
            )
        if kind is ProviderKind.OPENAI_COMPATIBLE:
            return await self._request(
                'GET',
                f'{base_url.rstrip("/")}/models',
                headers=headers,
                parser=lambda payload: parse_openai_compatible_models(
                    payload, model=model, source_ref=f'{base_url}/models'
                ),
            )
        return None

    async def _request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        parser: Callable[[dict[str, Any]], ReasoningCapability | None],
        json: dict[str, Any] | None = None,
    ) -> ReasoningCapability | None:
        """Выполнить запрос и разобрать ответ; ошибки не поднимаются наружу."""
        try:
            async with self._client(headers) as client:
                response = await client.request(method, url, json=json)
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            _log.warning(
                'capability: провайдер не отдал метаданные',
                extra={'host': httpx.URL(url).host, 'error_type': type(exc).__name__},
            )
            return None
        if not isinstance(payload, dict):
            return None
        try:
            return parser(payload)
        except Exception as exc:  # noqa: BLE001 - кривой ответ провайдера не роняет скаутинг
            _log.warning(
                'capability: ответ провайдера не разобран',
                extra={'host': httpx.URL(url).host, 'error_type': type(exc).__name__},
            )
            return None

    def _client(self, headers: dict[str, str]) -> httpx.AsyncClient:
        """Клиент capability-запроса: общая фабрика HTTP-политики."""
        return create_async_http_factory(
            base_url='',
            timeout=self._timeout,
            headers=headers,
            transport=self._transport,
        )

    @staticmethod
    def _headers(profile: Any) -> dict[str, str]:
        """Собрать заголовки авторизации без раскрытия ключа в логах."""
        headers: dict[str, str] = {}
        if isinstance(profile, ApiProviderProfile):
            raw = profile.api_key.get_secret_value() if profile.api_key is not None else None
            if not raw:
                env_var = api_key_env_var(profile.provider_kind)
                raw = os.getenv(env_var) if env_var else None
            if raw:
                headers['Authorization'] = f'Bearer {raw}'
            default_headers = getattr(profile, 'default_headers', None)
            if isinstance(default_headers, dict):
                headers.update(default_headers)
        return headers
