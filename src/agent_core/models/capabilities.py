"""Скаутинг reasoning-возможностей моделей по API провайдеров.

Модуль не отправляет пользовательские запросы: это read-only диагностика,
которая нужна, чтобы не угадывать `reasoning_effort` и не отправлять его
модели, где параметр запрещён. Источники:

* Ollama — `POST /api/show`: `capabilities` и `thinking.values/default`;
* DeepSeek — `GET /models`: `effort.supported_levels/default_level`;
* OpenCode / OpenAI-совместимые шлюзы — `GET /models`:
  `capabilities.reasoning`, иногда `supported_parameters`;
* OpenAI — `/models` не отдаёт capability-поля, поэтому используется
  `model.profile` из `langchain-openai` и ручное переопределение в TOML.

Ручное переопределение в `config/llm.toml` имеет приоритет над live API:
оператор может зафиксировать политику, даже если провайдер молчит.
"""

from __future__ import annotations

import os
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import httpx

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

_log = get_logger(__name__)

#: Источник capability-данных.
type CapabilitySource = Literal['manual', 'live_api', 'langchain_profile', 'unknown']

#: Ожидаемая длина пары `(min, max)` в `budget`.
_BUDGET_LEN = 2

#: Предел записей capability-кэша: сервис живёт весь процесс.
_DEFAULT_CACHE_MAX_ENTRIES = 256


@dataclass(frozen=True, slots=True)
class ReasoningCapability:
    """Нормализованное описание reasoning-возможностей модели.

    Attributes:
        supported: Поддерживает ли модель reasoning.
        levels: Допустимые уровни; пустой кортеж означает «уровни неизвестны».
        default: Уровень по умолчанию, если провайдер его сообщает.
        toggle: Можно ли выключить thinking.
        budget: Диапазон thinking-токенов, если провайдер его задаёт.
        source: Откуда взяты данные.
        source_ref: URL endpoint'а, имя profile-источника или `config`.
    """

    supported: bool
    levels: tuple[str, ...] = ()
    default: str | None = None
    toggle: bool = False
    budget: tuple[int, int] | None = None
    source: CapabilitySource = 'unknown'
    source_ref: str = ''

    @classmethod
    def unknown(cls) -> ReasoningCapability:
        """Вернуть «данных нет»: вызывающий не должен включать reasoning."""
        return cls(supported=False)


def parse_capability_section(
    section: ReasoningCapabilitySection,
    *,
    source: CapabilitySource,
    source_ref: str,
) -> ReasoningCapability:
    """Преобразовать ручную секцию конфига в capability."""
    supported = section.supported if section.supported is not None else bool(section.levels)
    return ReasoningCapability(
        supported=supported,
        levels=tuple(section.levels),
        default=section.default,
        toggle=bool(section.toggle),
        budget=section.budget,
        source=source,
        source_ref=source_ref,
    )


def parse_langchain_profile(profile: Any, *, source_ref: str) -> ReasoningCapability | None:
    """Прочитать `model.profile` LangChain, если он содержит reasoning-поля."""
    if not isinstance(profile, dict):
        return None
    if 'reasoning_output' not in profile:
        return None
    levels = profile.get('reasoning_effort_levels')
    return ReasoningCapability(
        supported=bool(profile.get('reasoning_output')),
        levels=tuple(str(item) for item in levels) if isinstance(levels, list | tuple) else (),
        default=profile.get('reasoning_effort_default')
        if isinstance(profile.get('reasoning_effort_default'), str)
        else None,
        source='langchain_profile',
        source_ref=source_ref,
    )


def parse_ollama_show(payload: dict[str, Any], *, source_ref: str) -> ReasoningCapability:
    """Разобрать ответ Ollama `/api/show`."""
    capabilities = payload.get('capabilities')
    if not isinstance(capabilities, list) or 'thinking' not in capabilities:
        return ReasoningCapability(supported=False, source='live_api', source_ref=source_ref)
    thinking = payload.get('thinking')
    if not isinstance(thinking, dict):
        return ReasoningCapability(supported=True, source='live_api', source_ref=source_ref)
    raw_values = thinking.get('values')
    values = raw_values if isinstance(raw_values, list) else []
    levels = tuple(str(value) for value in values if isinstance(value, str) and value.strip())
    toggle = any(value is False for value in values)
    default = thinking.get('default')
    return ReasoningCapability(
        supported=True,
        levels=levels,
        default=default if isinstance(default, str) and default.strip() else None,
        toggle=toggle,
        source='live_api',
        source_ref=source_ref,
    )


def parse_openai_compatible_models(
    payload: dict[str, Any],
    *,
    model: str,
    source_ref: str,
) -> ReasoningCapability | None:
    """Разобрать `/models` OpenAI-совместимого шлюза (OpenCode, OpenRouter, vLLM)."""
    item = _find_model(payload, model)
    if item is None:
        return None

    capabilities = item.get('capabilities')
    reasoning = capabilities.get('reasoning') if isinstance(capabilities, dict) else None
    if isinstance(reasoning, dict):
        supported = bool(reasoning.get('supported'))
        raw_levels = reasoning.get('effort')
        levels = tuple(str(level) for level in raw_levels) if isinstance(raw_levels, list | tuple) else ()
        raw_budget = reasoning.get('budget')
        return ReasoningCapability(
            supported=supported,
            levels=levels,
            toggle=bool(reasoning.get('toggle')),
            budget=_parse_budget(raw_budget),
            source='live_api',
            source_ref=source_ref,
        )

    supported_parameters = item.get('supported_parameters')
    if isinstance(supported_parameters, list) and (
        'reasoning' in supported_parameters or 'reasoning_effort' in supported_parameters
    ):
        return ReasoningCapability(supported=True, source='live_api', source_ref=source_ref)
    return None


def parse_deepseek_models(
    payload: dict[str, Any],
    *,
    model: str,
    source_ref: str,
) -> ReasoningCapability | None:
    """Разобрать `/models` DeepSeek: `effort.supported_levels/default_level`."""
    item = _find_model(payload, model)
    if item is None:
        return None
    effort = item.get('effort')
    if not isinstance(effort, dict):
        return None
    raw_levels = effort.get('supported_levels')
    levels = tuple(str(level) for level in raw_levels) if isinstance(raw_levels, list | tuple) else ()
    default = effort.get('default_level')
    return ReasoningCapability(
        supported=True,
        levels=levels,
        default=default if isinstance(default, str) and default.strip() else None,
        source='live_api',
        source_ref=source_ref,
    )


def parse_anthropic_models(
    payload: dict[str, Any],
    *,
    model: str,
    source_ref: str,
) -> ReasoningCapability | None:
    """Разобрать `/v1/models` Anthropic: `capabilities.effort/thinking`."""
    item = _find_model(payload, model)
    if item is None:
        return None
    capabilities = item.get('capabilities')
    if not isinstance(capabilities, dict):
        return None
    effort = capabilities.get('effort')
    levels: tuple[str, ...] = ()
    if isinstance(effort, dict):
        levels = tuple(
            name
            for name in ('low', 'medium', 'high', 'xhigh', 'max')
            if isinstance(effort.get(name), dict) and effort[name].get('supported')
        )
    thinking = capabilities.get('thinking')
    if not levels and not isinstance(thinking, dict):
        return None
    toggle = False
    if isinstance(thinking, dict):
        disabled = thinking.get('disabled')
        toggle = bool(disabled.get('supported')) if isinstance(disabled, dict) else False
    return ReasoningCapability(
        supported=bool(levels) or isinstance(thinking, dict),
        levels=levels,
        toggle=toggle,
        source='live_api',
        source_ref=source_ref,
    )


def _find_model(payload: dict[str, Any], model: str) -> dict[str, Any] | None:
    """Найти модель в ответе OpenAI/Anthropic-подобного каталога."""
    items = payload.get('data')
    if not isinstance(items, list):
        return None
    for item in items:
        if isinstance(item, dict) and str(item.get('id') or '') == model:
            return item
    return None


def _parse_budget(raw: Any) -> tuple[int, int] | None:
    """Разобрать `budget` из списка или `{min, max}`."""
    if isinstance(raw, list | tuple) and len(raw) == _BUDGET_LEN:
        low, high = raw
        if isinstance(low, int) and isinstance(high, int):
            return low, high
    if isinstance(raw, dict):
        low, high = raw.get('min'), raw.get('max')
        if isinstance(low, int) and isinstance(high, int):
            return low, high
    return None


def model_identifier(model: BaseChatModel) -> str:
    """Вернуть идентификатор модели для поиска в capability-каталоге."""
    getter = getattr(model, '_get_ls_params', None)
    params = getter() if callable(getter) else {}
    if isinstance(params, dict):
        for key in ('ls_model_name', 'model_name', 'model'):
            value = params.get(key)
            if isinstance(value, str) and value:
                return value
    for attr in ('model_name', 'model'):
        value = getattr(model, attr, None)
        if isinstance(value, str) and value:
            return value
    return type(model).__name__


def static_capability(
    config: LLMConfig,
    model: BaseChatModel,
    *,
    provider_hint: str | None = None,
) -> ReasoningCapability | None:
    """Разрешить capability без сети: manual override или `model.profile`.

    Используется middleware на горячем пути: live-скаутинг сюда не ходит.
    """
    model_id = model_identifier(model)
    manual: ReasoningCapabilitySection | None = None
    if provider_hint:
        manual = config.capability_override(provider_hint, model_id)
    if manual is None:
        manual = _capability_override_by_model(config, model_id)
    if manual is not None:
        return parse_capability_section(manual, source='manual', source_ref='config')
    return parse_langchain_profile(
        getattr(model, 'profile', None),
        source_ref=f'langchain:{model_id}',
    )


def _capability_override_by_model(
    config: LLMConfig,
    model_id: str,
) -> ReasoningCapabilitySection | None:
    """Найти manual override по модели, если он ровно один."""
    matches = [section for key, section in config.capabilities.items() if key.partition(':')[2] == model_id]
    return matches[0] if len(matches) == 1 else None


class ReasoningCapabilityService:
    """Read-only сервис capability-данных с TTL-кэшем."""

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

    def clear_cache(self) -> None:
        """Сбросить кэш (тесты и перезагрузка конфига)."""
        self._cache.clear()

    async def resolve(
        self,
        provider: str,
        model: str,
        *,
        model_instance: BaseChatModel | None = None,
        refresh: bool = False,
    ) -> ReasoningCapability:
        """Разрешить capability по цепочке manual → live API → model.profile.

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
        manual = self._config.capability_override(provider, model)
        if manual is not None:
            return parse_capability_section(manual, source='manual', source_ref='config')

        try:
            profile = self._config.profile(provider)
        except Exception as exc:  # noqa: BLE001 - диагностика не должна падать на неизвестном профиле
            _log.warning(
                'capability: профиль провайдера не разрешён',
                extra={'provider': provider, 'model': model, 'error_type': type(exc).__name__},
            )
            return ReasoningCapability.unknown()

        live = await self._live(model, profile)
        if live is not None:
            return live

        profile_capability = parse_langchain_profile(
            getattr(model_instance, 'profile', None),
            source_ref=f'langchain:{provider}:{model}',
        )
        if profile_capability is not None:
            return profile_capability
        return ReasoningCapability.unknown()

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
        return parser(payload)

    def _client(self, headers: dict[str, str]) -> httpx.AsyncClient:
        """Клиент capability-запроса: общая фабрика HTTP-политики вне тестов."""
        if self._transport is not None:
            # Внедрённый MockTransport подменяет сеть; фабричный RetryTransport его не принимает.
            return httpx.AsyncClient(
                timeout=self._timeout,
                headers=headers,
                trust_env=False,
                follow_redirects=False,
                transport=self._transport,
            )
        return create_async_http_factory(
            base_url='',
            timeout=self._timeout,
            headers=headers,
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
