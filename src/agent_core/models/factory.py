"""Публичный API под-движка чат-моделей.

`get_chat_model` возвращает готовый `BaseChatModel`, который напрямую передаётся
в `create_deep_agent` (или `create_agent`):

    ```python
    from deepagents import create_deep_agent
    from src.agent_core.models import get_chat_model

    agent = create_deep_agent(model=get_chat_model(), tools=[...])
    ```

Ключевые решения:
    * возвращается именно `BaseChatModel`, а не `Runnable` — `create_deep_agent`
      и `create_agent` принимают `str | BaseChatModel`, поэтому `with_fallbacks`
      здесь осознанно не применяется (он даёт `RunnableWithFallbacks` и ломает
      контракт; деградацию провайдеров лучше решать middleware/роутером уровнем выше);
    * экземпляры кэшируются: за ними стоят httpx-пулы соединений, пересоздавать
      их на каждый вызов агента дорого;
    * доступность провайдера проверяется отдельно и асинхронно
      (`check_provider`), чтобы конструктор модели не делал сетевых вызовов.

Кэш не потокобезопасен по записи и рассчитан на один event loop процесса; при
многопоточном использовании прогревайте модели на старте приложения.
"""

from __future__ import annotations

import hashlib
import os
from collections import OrderedDict
from dataclasses import dataclass
from time import perf_counter
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import SecretStr, ValidationError

from src.agent_core.models.errors import ProviderConfigError
from src.agent_core.models.providers import resolve_builder
from src.agent_core.models.settings import (
    ApiProviderProfile,
    LLMConfig,
    LocalProviderProfile,
    ModelArgsSection,
    ProviderKind,
    ProviderProfile,
    api_key_env_var,
    default_base_url,
)
from src.infrastructure.http.http_factory import create_async_http_factory
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Mapping

    from langchain_core.language_models import BaseChatModel

_log = get_logger(__name__)

#: Кэш собранных чат-моделей: ключ — имя профиля + отпечаток переопределений.
#: Ограничен по размеру, чтобы разные override-конфигурации не копили httpx-пулы.
_MODELS: OrderedDict[tuple[str, str], BaseChatModel] = OrderedDict()
_MAX_CACHED_MODELS = 64


@dataclass(frozen=True, slots=True)
class ProviderHealth:
    """Результат проверки доступности провайдера.

    Attributes:
        provider: Имя профиля из конфигурации.
        kind: Вид провайдера.
        model: Идентификатор модели из профиля.
        available: Доступен ли endpoint провайдера.
        model_available: Доступна ли конкретная модель. `None`, если провайдер
            не позволяет проверить это дешёвым запросом.
        latency_ms: Длительность проверки в миллисекундах.
        detail: Причина недоступности либо дополнительный контекст.
    """

    provider: str
    kind: ProviderKind
    model: str
    available: bool
    model_available: bool | None = None
    latency_ms: float = 0.0
    detail: str | None = None


def get_chat_model(
    provider: str | None = None,
    *,
    config: LLMConfig | None = None,
    cache: bool = True,
    **overrides: Any,
) -> BaseChatModel:
    """Вернуть чат-модель провайдера, пригодную для `create_agent`.

    Args:
        provider: Имя профиля из конфигурации; при `None` берётся
            `default_provider` (по умолчанию — локальный сервинг).
        config: Готовый конфиг; при `None` используется `LLMConfig.load()`.
        cache: Переиспользовать ранее собранный экземпляр модели.
        overrides: Переопределения полей профиля (`model`, `temperature`,
            `num_ctx`, `params` и т.д.). Проходят валидацию профиля.

    Returns:
        Экземпляр `BaseChatModel` выбранного провайдера.

    Raises:
        UnknownProviderError: Если профиль не объявлен в конфигурации.
        ProviderConfigError: Если профиль или переопределения некорректны.
        ProviderNotInstalledError: Если не установлена интеграция LangChain.
    """
    resolved_config = config or LLMConfig.load()
    name = (provider or resolved_config.default_provider).strip().lower()
    return _get_or_build_chat_model(resolved_config, name, cache=cache, overrides=overrides)


def get_chat_model_for_target(
    provider: str,
    *,
    config: LLMConfig | None = None,
    model: str = '',
    api_key: str | SecretStr | None = None,
    cache: bool = True,
    overrides: Mapping[str, Any] | None = None,
) -> BaseChatModel:
    """Собрать чат-модель для уже разрешённой цели модели.

    Вызывается после `ModelResolver`: видимость/allowlist/credential проверены
    резолвером, здесь только подставляются модель и ключ в профиль конфигурации
    с сохранением каталога аргументов и кэша. Публичный `get_chat_model` остаётся
    входом для остальных сценариев, но bootstrap-сборка идёт через эту функцию.

    Args:
        provider: Идентификатор разрешённого app-провайдера.
        config: Готовый конфиг; при `None` используется `LLMConfig.load()`.
        model: Итоговый идентификатор модели из резолвера.
        api_key: Ключ на границе сборки клиента; пустой — профиль/env.
        cache: Использовать ли кэш собранных экземпляров.
        overrides: Дополнительные переопределения профиля.

    Returns:
        Экземпляр `BaseChatModel`.

    Raises:
        UnknownProviderError: Профиль не найден в конфигурации.
        ProviderConfigError: Профиль или переопределения некорректны.
        ProviderNotInstalledError: Не установлена интеграция LangChain.
    """
    resolved_config = config or LLMConfig.load()
    name = provider.strip().lower()
    merged: dict[str, Any] = dict(overrides or {})
    if model.strip():
        merged['model'] = model.strip()
    if api_key:
        merged['api_key'] = api_key
    return _get_or_build_chat_model(
        resolved_config,
        name,
        cache=cache and not bool(api_key),
        overrides=merged,
    )


def _get_or_build_chat_model(
    resolved_config: LLMConfig,
    name: str,
    *,
    cache: bool,
    overrides: Mapping[str, Any],
) -> BaseChatModel:
    """Применить переопределения профиля и вернуть модель с учётом кэша."""
    base = resolved_config.profile(name)
    effective_model = str(overrides.get('model') or base.model)
    if not effective_model.strip():
        raise ProviderConfigError(
            f'Не задана модель для провайдера {name!r}: укажите model в config/llm.toml или LLM_{name.upper()}__MODEL'
        )
    entry = resolved_config.model_args(name, effective_model)
    profile = _resolve_profile(base, entry, dict(overrides))

    key = (name, _fingerprint(profile))
    if cache and key in _MODELS:
        _MODELS.move_to_end(key)
        _log.debug(
            'чат-модель взята из кэша',
            extra={'provider': name, 'kind': profile.provider_kind.value, 'model': profile.model},
        )
        return _MODELS[key]

    model = resolve_builder(profile.provider_kind)(profile)
    _log.debug(
        'чат-модель собрана',
        extra={'provider': name, 'kind': profile.provider_kind.value, 'model': profile.model, 'cached': cache},
    )

    if cache:
        _MODELS[key] = model
        _MODELS.move_to_end(key)
        while len(_MODELS) > _MAX_CACHED_MODELS:
            _MODELS.popitem(last=False)
    return model


def reset_model_cache() -> None:
    """Очистить кэш собранных чат-моделей.

    Нужен в тестах и при горячей перезагрузке конфигурации.
    """
    _MODELS.clear()


async def check_provider(
    provider: str | None = None,
    *,
    config: LLMConfig | None = None,
) -> ProviderHealth:
    """Проверить доступность провайдера дешёвым HTTP-запросом.

    Для Ollama запрашивается `/api/tags` и дополнительно проверяется наличие
    нужного тега модели; для внешних API — `/models` с заголовком авторизации.

    Args:
        provider: Имя профиля; при `None` берётся `default_provider`.
        config: Готовый конфиг; при `None` используется `LLMConfig.load()`.

    Returns:
        Результат проверки. Сетевые ошибки не поднимаются, а попадают в `detail`.

    Raises:
        UnknownProviderError: Если профиль не объявлен в конфигурации.
    """
    resolved_config = config or LLMConfig.load()
    name = (provider or resolved_config.default_provider).strip().lower()
    profile = resolved_config.profile(name)

    base_url = _health_base_url(profile)
    if base_url is None:
        _log.warning(
            'не удалось определить base_url для health-check провайдера',
            extra={'provider': name, 'kind': profile.provider_kind.value, 'model': profile.model},
        )
        return ProviderHealth(
            provider=name,
            kind=profile.provider_kind,
            model=profile.model,
            available=False,
            detail='не удалось определить base_url для проверки',
        )

    path = '/api/tags' if profile.provider_kind is ProviderKind.OLLAMA else '/models'
    started = perf_counter()
    try:
        payload = await _fetch_json(
            base_url,
            path,
            _health_headers(profile),
            request_timeout=resolved_config.health_check_timeout,
        )
    except (httpx.HTTPError, ValueError) as exc:
        elapsed = (perf_counter() - started) * 1000
        _log.warning(
            'провайдер недоступен',
            extra={'provider': name, 'kind': profile.provider_kind.value, 'error_type': type(exc).__name__},
        )
        return ProviderHealth(
            provider=name,
            kind=profile.provider_kind,
            model=profile.model,
            available=False,
            latency_ms=round(elapsed, 2),
            detail=f'{type(exc).__name__}: {exc}',
        )

    elapsed = round((perf_counter() - started) * 1000, 2)
    model_present = _model_present(payload, profile.model)
    if model_present is False:
        _log.warning(
            'провайдер доступен, но модель не найдена на сервере',
            extra={'provider': name, 'kind': profile.provider_kind.value, 'model': profile.model},
        )
    else:
        _log.debug(
            'провайдер прошёл health-check',
            extra={
                'provider': name,
                'kind': profile.provider_kind.value,
                'model': profile.model,
                'model_available': model_present,
                'latency_ms': elapsed,
            },
        )
    return ProviderHealth(
        provider=name,
        kind=profile.provider_kind,
        model=profile.model,
        available=True,
        model_available=model_present,
        latency_ms=elapsed,
    )


async def check_default_provider_on_startup(
    *,
    config: LLMConfig | None = None,
) -> ProviderHealth:
    """Проверить провайдера по умолчанию при старте приложения и залогировать вердикт.

    Сетевые сбои не поднимаются наружу: результат возвращается как `ProviderHealth`,
    а деградация отражается в логах уровнем `WARNING`. Решение о том, блокирует ли
    это работу UI, остаётся за вызывающим кодом (Composition Root / UI-адаптер).

    Args:
        config: Готовый конфиг; при `None` используется `LLMConfig.load()`.

    Returns:
        Результат проверки провайдера по умолчанию.
    """
    resolved_config = config or LLMConfig.load()
    health = await check_provider(resolved_config.default_provider, config=resolved_config)
    log_extra: dict[str, Any] = {
        'provider': health.provider,
        'kind': health.kind.value,
        'model': health.model,
        'model_available': health.model_available,
        'latency_ms': health.latency_ms,
    }
    if not health.available:
        log_extra['detail'] = health.detail
        _log.warning('провайдер LLM по умолчанию недоступен на старте', extra=log_extra)
    elif health.model_available is False:
        _log.warning('модель провайдера по умолчанию отсутствует на сервере', extra=log_extra)
    else:
        _log.debug('провайдер LLM по умолчанию доступен', extra=log_extra)
    return health


async def _fetch_json(base_url: str, path: str, headers: dict[str, str], *, request_timeout: float) -> Any:
    """Выполнить GET-запрос и вернуть распарсенный JSON.

    Args:
        base_url: Базовый URL провайдера.
        path: Относительный путь запроса.
        headers: Заголовки запроса.
        request_timeout: Таймаут запроса в секундах (`health_check_timeout`).

    Returns:
        Тело ответа, разобранное как JSON.

    Raises:
        httpx.HTTPError: При сетевой ошибке или неуспешном статусе.
        ValueError: Если тело ответа не является корректным JSON.
    """
    client = create_async_http_factory(
        base_url=base_url,
        timeout=request_timeout,
        attempts=1,
        verify=base_url.startswith('https://'),
        headers=headers or None,
    )
    async with client:
        response = await client.get(path)
        response.raise_for_status()
        return response.json()


def _health_base_url(profile: ProviderProfile) -> str | None:
    """Определить базовый URL для health-check.

    Args:
        profile: Профиль провайдера.

    Returns:
        Базовый URL без завершающего слэша либо `None`, если он неизвестен.
    """
    explicit = profile.base_url if isinstance(profile, ApiProviderProfile | LocalProviderProfile) else None
    base_url = explicit or default_base_url(profile.provider_kind)
    return base_url.rstrip('/') if base_url else None


def _health_headers(profile: ProviderProfile) -> dict[str, str]:
    """Собрать заголовки авторизации для health-check.

    Args:
        profile: Профиль провайдера.

    Returns:
        Заголовки запроса; пустой словарь для локального сервинга.
    """
    if not isinstance(profile, ApiProviderProfile):
        return {}

    env_var = api_key_env_var(profile.provider_kind)
    raw = profile.api_key.get_secret_value() if profile.api_key else (os.getenv(env_var) if env_var else None)
    return {'Authorization': f'Bearer {raw}'} if raw else {}


def _model_present(payload: Any, model: str) -> bool | None:
    """Проверить наличие модели в ответе провайдера.

    Понимает два формата: `{'models': [{'model': ...}]}` (Ollama) и
    `{'data': [{'id': ...}]}` (OpenAI-совместимые API).

    Args:
        payload: Разобранное тело ответа.
        model: Искомый идентификатор модели.

    Returns:
        `True`/`False` при распознанном формате, иначе `None`.
    """
    if not isinstance(payload, dict):
        return None

    items = payload.get('models') or payload.get('data')
    if not isinstance(items, list):
        return None

    known = {str(item.get('model') or item.get('name') or item.get('id')) for item in items if isinstance(item, dict)}
    return model in known or f'{model}:latest' in known


def _resolve_profile(
    base: ProviderProfile,
    entry: ModelArgsSection | None,
    overrides: dict[str, Any],
) -> ProviderProfile:
    """Собрать эффективный профиль из базы, каталога `[models.*]` и overrides.

    Порядок: база -> каталог (только явно заданные поля) -> явные overrides.
    `omit` объединяется из всех трёх источников и применяется последним:
    safety-политика модели не должна обходиться локальным `AgentSpec.model_params`.

    Args:
        base: Базовый профиль провайдера.
        entry: Секция аргументов для конкретной модели либо `None`.
        overrides: Явные переопределения профиля.

    Returns:
        Провалидированный профиль с очищенными `omit`-полями.
    """
    merged = base.model_dump()
    if entry is not None:
        merged.update(entry.model_dump(exclude_unset=True))
    merged.update(overrides)
    try:
        profile = type(base).model_validate(merged)
    except ValidationError as exc:
        raise ProviderConfigError(f'Некорректные аргументы профиля: {exc}') from exc
    omit = _omit_union(base.omit, entry.omit if entry is not None else (), overrides.get('omit'))
    if omit:
        profile = profile.model_copy(update={'omit': omit})
    profile = profile.without_omitted()
    from src.agent_core.models.args import validate_args_for_kind  # noqa: PLC0415 - разрыв цикла factory ↔ args

    try:
        validate_args_for_kind(profile.provider_kind, profile)
    except ValueError as exc:
        raise ProviderConfigError(f'Некорректные аргументы профиля: {exc}') from exc
    return profile


def _omit_union(*values: Any) -> tuple[str, ...]:
    """Объединить списки `omit`, сохранив порядок первого появления."""
    ordered: list[str] = []
    for value in values:
        if not value:
            continue
        items = (value,) if isinstance(value, str) else value
        for item in items:
            if item not in ordered:
                ordered.append(str(item))
    return tuple(ordered)


def _fingerprint(profile: ProviderProfile) -> str:
    """Построить стабильный отпечаток профиля для ключа кэша.

    `model_dump(mode='json')` превращает `SecretStr` в `'**********'`, из-за чего
    профили с разными API-ключами получали один и тот же кэш. Секреты заменяются
    на SHA-256-дайджест: значение не раскрывается, но различие сохраняется.

    Args:
        profile: Профиль провайдера.

    Returns:
        Строковое представление профиля без раскрытия секретов.
    """

    def _normalize(value: Any) -> Any:
        if isinstance(value, SecretStr):
            digest = hashlib.sha256(value.get_secret_value().encode()).hexdigest()
            return f'sha256:{digest}'
        if isinstance(value, dict):
            return {key: _normalize(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [_normalize(item) for item in value]
        return value

    return repr(sorted(_normalize(profile.model_dump(mode='python')).items()))
