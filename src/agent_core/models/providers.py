"""Сборщики `BaseChatModel` по видам провайдеров.

Модуль содержит реестр `ProviderKind -> builder` и сами билдеры. Интеграции
LangChain импортируются лениво: приложению не нужен `langchain-openai`, если
оно ходит только в Ollama и Mistral. Отсутствие пакета превращается в понятную
`ProviderNotInstalledError` вместо голого `ImportError`.

Точка расширения: `register_builder` позволяет подменить или добавить билдер
(например, обернуть модель кастомным rate-limiter или заменить OpenAI-совместимый
путь на `ChatOpenRouter` из `langchain-openrouter`).
"""

from __future__ import annotations

import ipaddress
import os
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from pydantic import SecretStr

from src.agent_core.models.args import managed_values
from src.agent_core.models.errors import ProviderConfigError, ProviderNotInstalledError, UnknownProviderError
from src.agent_core.models.protocols import ChatProtocol, build_protocol_chat_model
from src.agent_core.models.settings import (
    ApiProviderProfile,
    CustomProviderProfile,
    LLMConfig,
    LocalProviderProfile,
    ProviderKind,
    ProviderProfile,
    api_key_env_var,
)
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Callable

    from langchain_core.language_models import BaseChatModel
    from langchain_core.rate_limiters import InMemoryRateLimiter

_log = get_logger(__name__)

#: Сигнатура билдера чат-модели.
type ChatModelBuilder = Callable[[ProviderProfile], 'BaseChatModel']

#: SDK LangChain для каждого вида провайдера: импорт стоит секунды на Windows.
_INTEGRATION_MODULES: dict[ProviderKind, str] = {
    ProviderKind.OLLAMA: 'langchain_ollama',
    ProviderKind.MISTRALAI: 'langchain_mistralai',
    ProviderKind.OPENAI: 'langchain_openai',
    ProviderKind.DEEPSEEK: 'langchain_deepseek',
    ProviderKind.OPENAI_COMPATIBLE: 'langchain_openai',
}

#: Кэш `InMemoryRateLimiter` на профиль провайдера (общий лимит для основного агента и саб-агентов).
_RATE_LIMITERS: dict[tuple[str, str, float], InMemoryRateLimiter] = {}


def resolve_rate_limiter(profile: ProviderProfile) -> InMemoryRateLimiter | None:
    """Вернуть общий `InMemoryRateLimiter` для профиля провайдера, если задан `rate_limit_rps`.

    Args:
        profile: Профиль провайдера.

    Returns:
        Экземпляр `InMemoryRateLimiter` либо `None`, если лимит не задан.
    """
    if profile.rate_limit_rps is None:
        return None
    from langchain_core.rate_limiters import InMemoryRateLimiter  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    endpoint = getattr(profile, 'base_url', None) or ''
    key = (profile.provider_kind.value, str(endpoint), float(profile.rate_limit_rps))
    if key not in _RATE_LIMITERS:
        _RATE_LIMITERS[key] = InMemoryRateLimiter(
            requests_per_second=float(profile.rate_limit_rps),
            check_every_n_seconds=0.1,
            max_bucket_size=max(1.0, float(profile.rate_limit_rps)),
        )
    return _RATE_LIMITERS[key]


def reset_rate_limiters() -> None:
    """Очистить кэш `InMemoryRateLimiter` (для тестов и перезагрузки конфига)."""
    _RATE_LIMITERS.clear()


def _drop_none(values: dict[str, Any]) -> dict[str, Any]:
    """Убрать ключи со значением `None`.

    Нужен, чтобы не перебивать дефолты интеграций LangChain явными `None`.

    Args:
        values: Сырые kwargs конструктора.

    Returns:
        Копия словаря без пустых значений.
    """
    return {key: value for key, value in values.items() if value is not None}


def _require_profile[T: ProviderProfile](profile: ProviderProfile, expected: type[T]) -> T:
    """Проверить тип профиля перед сборкой модели.

    Args:
        profile: Профиль из конфигурации.
        expected: Ожидаемый класс профиля.

    Returns:
        Тот же профиль с уточнённым типом.

    Raises:
        ProviderConfigError: Если тип профиля не совпадает с ожидаемым.
    """
    if not isinstance(profile, expected):
        raise ProviderConfigError(f'Ожидался профиль {expected.__name__}, получен {type(profile).__name__}')
    return profile


def _resolve_api_key(profile: ApiProviderProfile, *, allow_no_auth: bool = False) -> SecretStr:
    """Получить ключ доступа из профиля, явной ссылки или окружения.

    Args:
        profile: Профиль внешнего API-провайдера.
        allow_no_auth: Допустимо ли соединение без ключа (явно `no_auth` или
            loopback-адрес локальной модели).

    Returns:
        Ключ доступа; для допустимого no-auth соединения — placeholder, который
        не сохраняется в конфиге и не раскрывается в логах.

    Raises:
        ProviderConfigError: Если ключ не задан и соединение требует auth.
    """
    key = _optional_api_key(profile, allow_no_auth=allow_no_auth)
    return key if key is not None else SecretStr(cast('Any', _NO_AUTH_PLACEHOLDER))


def _optional_api_key(profile: ApiProviderProfile, *, allow_no_auth: bool = False) -> SecretStr | None:
    """Вернуть ключ профиля либо `None` для допустимого no-auth соединения."""
    if profile.api_key is not None:
        raw = profile.api_key.get_secret_value().strip()
        if raw:
            return profile.api_key

    credential_ref = profile.credential_ref.strip()
    if credential_ref:
        raw = os.getenv(credential_ref)
        if raw and raw.strip():
            return SecretStr(raw.strip())

    env_var = api_key_env_var(profile.provider_kind)
    raw = os.getenv(env_var) if env_var else None
    if raw and raw.strip():
        return SecretStr(raw.strip())
    if allow_no_auth and (profile.no_auth or _is_loopback_base_url(profile.base_url)):
        return None
    source = credential_ref or env_var or 'credential_ref'
    raise ProviderConfigError(
        f'Не задан api_key для провайдера {profile.provider_kind.value!r}: '
        f'укажите его в конфиге или в переменной окружения {source}'
    )


def _is_loopback_base_url(base_url: str | None) -> bool:
    """Проверить, указывает ли endpoint профиля на loopback."""
    if not base_url or not base_url.strip():
        return False
    host = (urlsplit(base_url.strip()).hostname or '').strip('[]').lower()
    if host in {'localhost', '127.0.0.1', '::1'}:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        _log.debug('хост не является IP-адресом', extra={'code': 'llm_host_not_ip'})
        return False


#: Placeholder для SDK, требующего формально непустой ключ no-auth соединения.
_NO_AUTH_PLACEHOLDER = 'not-needed'


def build_ollama(profile: ProviderProfile) -> BaseChatModel:
    """Собрать чат-модель локального сервинга Ollama.

    Ollama-клиент не знает про `timeout`/`max_retries` на уровне модели, поэтому
    таймаут пробрасывается в httpx-клиент через `client_kwargs`, а ретраи
    остаются ответственностью вызывающего слоя (LangGraph / middleware).

    Args:
        profile: Профиль локального сервинга.

    Returns:
        Экземпляр `ChatOllama`.

    Raises:
        ProviderNotInstalledError: Если не установлен `langchain-ollama`.
    """
    local = _require_profile(profile, LocalProviderProfile)
    managed = managed_values(local)
    reasoning = None if 'reasoning_effort' in local.omit else managed.get('reasoning_effort', local.reasoning)
    extra = _drop_none(
        {
            'temperature': managed.get('temperature'),
            'top_p': managed.get('top_p'),
            'top_k': managed.get('top_k'),
            'seed': managed.get('seed'),
            'repeat_penalty': managed.get('repetition_penalty'),
            'num_ctx': local.num_ctx,
            'num_predict': local.num_predict if local.num_predict is not None else managed.get('max_tokens'),
            'keep_alive': local.keep_alive,
            'reasoning': reasoning,
            'rate_limiter': resolve_rate_limiter(local),
            'validate_model_on_init': local.validate_model_on_init,
        }
    )
    model = build_protocol_chat_model(
        ChatProtocol.OLLAMA,
        model=local.model,
        base_url=local.base_url,
        timeout=local.timeout,
        extra=extra,
        params=local.params,
    )
    if local.num_ctx is not None:
        # Профиль окна нужен суммаризации и context editing до кэширования модели.
        model.profile = {'max_input_tokens': int(local.num_ctx)}
    return model


def build_mistral(profile: ProviderProfile) -> BaseChatModel:
    """Собрать чат-модель Mistral AI.

    Args:
        profile: Профиль внешнего API-провайдера.

    Returns:
        Экземпляр `ChatMistralAI`.

    Raises:
        ProviderNotInstalledError: Если не установлен `langchain-mistralai`.
    """
    api = _require_profile(profile, ApiProviderProfile)
    try:
        from langchain_mistralai import ChatMistralAI  # noqa: PLC0415 - ленивый импорт интеграции
    except ImportError as exc:
        raise ProviderNotInstalledError('langchain-mistralai', ProviderKind.MISTRALAI.value) from exc

    managed = managed_values(api)
    kwargs = _drop_none(
        {
            'temperature': managed.get('temperature'),
            'top_p': managed.get('top_p'),
            'max_tokens': managed.get('max_tokens'),
            'random_seed': managed.get('seed'),
            'reasoning_effort': managed.get('reasoning_effort'),
            # `endpoint` — alias для `base_url`.
            'endpoint': api.base_url,
            'rate_limiter': resolve_rate_limiter(api),
        }
    )
    return ChatMistralAI(
        model=api.model,
        api_key=_resolve_api_key(api),
        timeout=int(api.timeout),
        max_retries=api.max_retries,
        **kwargs,
        **api.params,
    )


def build_openai(profile: ProviderProfile) -> BaseChatModel:
    """Собрать чат-модель OpenAI.

    Args:
        profile: Профиль внешнего API-провайдера.

    Returns:
        Экземпляр `ChatOpenAI`.

    Raises:
        ProviderNotInstalledError: Если не установлен `langchain-openai`.
    """
    api = _require_profile(profile, ApiProviderProfile)
    managed = managed_values(api)
    api_key = _optional_api_key(api, allow_no_auth=True)
    extra = _drop_none(
        {
            'temperature': managed.get('temperature'),
            'top_p': managed.get('top_p'),
            'presence_penalty': managed.get('presence_penalty'),
            'frequency_penalty': managed.get('frequency_penalty'),
            'seed': managed.get('seed'),
            'max_tokens': managed.get('max_tokens'),
            'reasoning_effort': managed.get('reasoning_effort'),
            'verbosity': managed.get('verbosity'),
            'rate_limiter': resolve_rate_limiter(api),
        }
    )
    return build_protocol_chat_model(
        ChatProtocol.OPENAI_CHAT,
        model=api.model,
        base_url=api.base_url or '',
        api_key=api_key,
        timeout=api.timeout,
        max_retries=api.max_retries,
        extra=extra,
        params=api.params,
        no_auth=api_key is None,
    )


def build_deepseek(profile: ProviderProfile) -> BaseChatModel:
    """Собрать чат-модель DeepSeek.

    Args:
        profile: Профиль внешнего API-провайдера.

    Returns:
        Экземпляр `ChatDeepSeek`.

    Raises:
        ProviderNotInstalledError: Если не установлен `langchain-deepseek`.
    """
    api = _require_profile(profile, ApiProviderProfile)
    try:
        from langchain_deepseek import ChatDeepSeek  # noqa: PLC0415 - ленивый импорт интеграции
    except ImportError as exc:
        raise ProviderNotInstalledError('langchain-deepseek', ProviderKind.DEEPSEEK.value) from exc

    managed = managed_values(api)
    kwargs = _drop_none(
        {
            'temperature': managed.get('temperature'),
            'top_p': managed.get('top_p'),
            'presence_penalty': managed.get('presence_penalty'),
            'frequency_penalty': managed.get('frequency_penalty'),
            'seed': managed.get('seed'),
            'max_tokens': managed.get('max_tokens'),
            'reasoning_effort': managed.get('reasoning_effort'),
            'base_url': api.base_url,
            'rate_limiter': resolve_rate_limiter(api),
        }
    )
    return ChatDeepSeek(
        model=api.model,
        api_key=_resolve_api_key(api),
        timeout=api.timeout,
        max_retries=api.max_retries,
        **kwargs,
        **api.params,
    )


def build_openai_compatible(profile: ProviderProfile) -> BaseChatModel:
    """Собрать чат-модель произвольного OpenAI-совместимого провайдера.

    Работает с OpenRouter, vLLM, LM Studio, Together, LiteLLM-proxy: путь один и
    тот же — `ChatOpenAI` с подменённым `base_url`. Провайдер-специфичные поля
    ответа (например, метаданные роутинга OpenRouter) при этом не разбираются;
    если они нужны, зарегистрируйте свой билдер через `register_builder`.

    Args:
        profile: Профиль кастомного провайдера.

    Returns:
        Экземпляр `ChatOpenAI`, настроенный на сторонний шлюз.

    Raises:
        ProviderNotInstalledError: Если не установлен `langchain-openai`.
    """
    custom = _require_profile(profile, CustomProviderProfile)
    managed = managed_values(custom)
    api_key = _optional_api_key(custom, allow_no_auth=True)
    extra = _drop_none(
        {
            'temperature': managed.get('temperature'),
            'top_p': managed.get('top_p'),
            'presence_penalty': managed.get('presence_penalty'),
            'frequency_penalty': managed.get('frequency_penalty'),
            'seed': managed.get('seed'),
            'max_tokens': managed.get('max_tokens'),
            'reasoning_effort': managed.get('reasoning_effort'),
            'extra_body': managed.get('extra_body'),
            'rate_limiter': resolve_rate_limiter(custom),
        }
    )
    headers = dict(custom.default_headers) if custom.default_headers else None
    return build_protocol_chat_model(
        ChatProtocol.OPENAI_CHAT,
        model=custom.model,
        base_url=custom.base_url,
        api_key=api_key,
        timeout=custom.timeout,
        max_retries=custom.max_retries,
        headers=headers,
        extra=extra,
        params=custom.params,
        no_auth=api_key is None,
    )


def _import_chat_openai(kind: ProviderKind) -> type[Any]:
    """Лениво импортировать `ChatOpenAI`.

    Args:
        kind: Вид провайдера, ради которого выполняется импорт.

    Returns:
        Класс `ChatOpenAI`.

    Raises:
        ProviderNotInstalledError: Если не установлен `langchain-openai`.
    """
    try:
        from langchain_openai import ChatOpenAI  # noqa: PLC0415 - ленивый импорт интеграции
    except ImportError as exc:
        raise ProviderNotInstalledError('langchain-openai', kind.value) from exc
    return ChatOpenAI


#: Реестр билдеров по видам провайдеров.
_BUILDERS: dict[ProviderKind, ChatModelBuilder] = {
    ProviderKind.OLLAMA: build_ollama,
    ProviderKind.MISTRALAI: build_mistral,
    ProviderKind.OPENAI: build_openai,
    ProviderKind.DEEPSEEK: build_deepseek,
    ProviderKind.OPENAI_COMPATIBLE: build_openai_compatible,
}


def register_builder(kind: ProviderKind, builder: ChatModelBuilder) -> None:
    """Зарегистрировать или заменить билдер для вида провайдера.

    Args:
        kind: Вид провайдера.
        builder: Функция сборки чат-модели по профилю.
    """
    _BUILDERS[kind] = builder


def resolve_builder(kind: ProviderKind) -> ChatModelBuilder:
    """Вернуть билдер для вида провайдера.

    Args:
        kind: Вид провайдера.

    Returns:
        Зарегистрированный билдер.

    Raises:
        ProviderConfigError: Если билдер не зарегистрирован.
    """
    builder = _BUILDERS.get(kind)
    if builder is None:
        raise ProviderConfigError(f'Нет билдера для вида провайдера {kind.value!r}')
    return builder


def preload_integrations(config: LLMConfig | None = None) -> tuple[str, ...]:
    """Импортировать SDK провайдеров, объявленных в конфигурации.

    Первый импорт `langchain_*` занимает секунды (Windows, антивирус, сеть),
    поэтому его платит первый пользовательский ход. Предзагрузка переносит эту
    цену на старт worker'а. Отсутствующий пакет не ошибка: профиль может быть
    объявлен, но не использоваться.

    Args:
        config: Готовая конфигурация LLM; при `None` загружается из окружения.

    Returns:
        Имена успешно импортированных модулей.
    """
    from importlib import import_module  # noqa: PLC0415 - импорт нужен только при прогреве

    resolved = config or LLMConfig.load()
    modules: set[str] = set()
    for name in resolved.provider_names():
        try:
            module = _INTEGRATION_MODULES.get(resolved.profile(name).provider_kind)
        except UnknownProviderError as exc:
            # Один рассинхронизированный профиль не отменяет прогрев остальных.
            _log.debug(
                'профиль провайдера не разрешён для предзагрузки',
                extra={'provider': name, 'error_type': type(exc).__name__},
            )
            continue
        if module is not None:
            modules.add(module)
    imported: list[str] = []
    for module in sorted(modules):
        try:
            import_module(module)
        except Exception as exc:  # noqa: BLE001 - предзагрузка не должна мешать старту
            _log.debug(
                'интеграция провайдера не предзагружена',
                extra={'module': module, 'error_type': type(exc).__name__},
            )
        else:
            imported.append(module)
    return tuple(imported)
