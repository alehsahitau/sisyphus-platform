"""Единая сборка чат-моделей по протоколу.

App-профили из `LLMConfig` и пользовательские провайдеры различаются тем, откуда
взяты endpoint, модель и ключ, но клиент для одного протокола (`openai_chat`,
`openai_responses`, `anthropic`, `ollama`) должен строиться одним путём.
Модуль отвечает именно за границу создания SDK-клиента: разрешение endpoint,
аргументов и credential происходит до неё, а здесь значение ключа попадает
только в конструктор клиента и не сохраняется в конфиге/кэше/логах.

Пакеты интеграций импортируются лениво, отсутствие пакета превращается в
`ProviderNotInstalledError` с именем требуемого дистрибутива.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import TYPE_CHECKING, Any, cast

from pydantic import SecretStr

from src.agent_core.models.errors import ProviderConfigError, ProviderNotInstalledError
from src.infrastructure.http import http_factory

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

__all__ = ['ChatProtocol', 'build_protocol_chat_model', 'normalize_chat_protocol']

#: Несохраняемый placeholder для SDK, которому формально нужен непустой ключ
#: (явно no-auth соединение вроде локального llama.cpp).
NO_AUTH_PLACEHOLDER = 'not-needed'


class ChatProtocol(StrEnum):
    """Закрытый набор протоколов чат-клиента."""

    OPENAI_CHAT = 'openai_chat'
    OPENAI_RESPONSES = 'openai_responses'
    ANTHROPIC = 'anthropic'
    OLLAMA = 'ollama'


def normalize_chat_protocol(raw: str | ChatProtocol) -> ChatProtocol:
    """Привести протокол к закрытому набору.

    Raises:
        ProviderConfigError: Протокол не поддержан.
    """
    value = str(raw).strip().lower()
    try:
        return ChatProtocol(value)
    except ValueError as exc:
        allowed = ', '.join(item.value for item in ChatProtocol)
        raise ProviderConfigError(f'Неизвестный протокол чат-модели {raw!r}; допустимо: {allowed}') from exc


def build_protocol_chat_model(  # noqa: PLR0913 - явный набор границей протокола и credential
    protocol: str | ChatProtocol,
    *,
    model: str,
    base_url: str = '',
    api_key: SecretStr | str | None = None,
    timeout: float = 60.0,
    max_retries: int = 0,
    headers: Mapping[str, str] | None = None,
    params: Mapping[str, Any] | None = None,
    extra: Mapping[str, Any] | None = None,
    no_auth: bool = False,
    guard_http: bool = False,
    allow_private: bool = False,
) -> BaseChatModel:
    """Собрать SDK-клиент чат-модели выбранного протокола.

    Args:
        protocol: Протокол (`openai_chat`, `openai_responses`, `anthropic`, `ollama`).
        model: Идентификатор модели; должен быть непустым.
        base_url: Адрес endpoint; пустой — дефолт SDK либо обязательный для Ollama.
        api_key: Разрешённый ключ на границе сборки клиента. Значение передаётся
            только в конструктор SDK.
        timeout: Таймаут запроса в секундах.
        max_retries: Повторы на стороне SDK.
        headers: Дополнительные заголовки каждого запроса.
        params: SDK-специфичные kwargs без перекрытия управляемых аргументов.
        extra: Уже переведённые аргументы профиля (temperature, num_ctx, ...).
        no_auth: Соединение явно без ключа; SDK допускает placeholder.
        guard_http: Создать guarded-клиенты/транспорты для реальных вызовов:
            без redirect'ов, proxy-env и с проверкой адреса каждого запроса.
        allow_private: Разрешить guarded-транспорту private/loopback (локальная
            модель); metadata и link-local остаются запрещены.

    Returns:
        Экземпляр `BaseChatModel` выбранного протокола.

    Raises:
        ProviderConfigError: Пустая модель/ключ или неизвестный протокол.
        ProviderNotInstalledError: Не установлен пакет интеграции протокола.
    """
    selected = model.strip()
    if not selected:
        raise ProviderConfigError('Не задана модель для сборки чат-модели.')
    protocol_value = normalize_chat_protocol(protocol)
    merged = dict(extra or {})
    if params:
        merged.update(params)
    raw_key = _secret_text(api_key)

    if protocol_value is ChatProtocol.OLLAMA:
        return _build_ollama(
            model=selected,
            base_url=base_url,
            timeout=timeout,
            headers=headers,
            kwargs=merged,
            guard_http=guard_http,
            allow_private=allow_private,
        )
    if protocol_value is ChatProtocol.ANTHROPIC:
        return _build_anthropic(
            model=selected,
            base_url=base_url,
            api_key=_require_key(raw_key, no_auth=no_auth),
            timeout=timeout,
            max_retries=max_retries,
            headers=headers,
            kwargs=merged,
            guard_http=guard_http,
            allow_private=allow_private,
        )
    if protocol_value is ChatProtocol.OPENAI_RESPONSES:
        merged.setdefault('use_responses_api', True)
        merged.setdefault('store', False)
        merged.setdefault('include', ['reasoning.encrypted_content'])
    return _build_openai(
        model=selected,
        base_url=base_url,
        api_key=_require_key(raw_key, no_auth=no_auth),
        timeout=timeout,
        max_retries=max_retries,
        headers=headers,
        kwargs=merged,
        guard_http=guard_http,
        allow_private=allow_private,
    )


def _secret_text(api_key: SecretStr | str | None) -> str:
    """Вернуть строку ключа для передачи в SDK без раскрытия в repr."""
    if api_key is None:
        return ''
    value = api_key.get_secret_value() if isinstance(api_key, SecretStr) else str(api_key)
    return value.strip()


def _require_key(raw: str, *, no_auth: bool) -> SecretStr:
    """Проверить ключ протокола; для явного no-auth вернуть placeholder."""
    if raw:
        return SecretStr(raw)
    if no_auth:
        return SecretStr(NO_AUTH_PLACEHOLDER)
    raise ProviderConfigError('Не задан api_key для выбранного протокола провайдера.')


def _with_common(
    *,
    model: str,
    timeout: float,
    max_retries: int,
    kwargs: dict[str, Any],
) -> dict[str, Any]:
    """Добавить общие параметры конструктора, не перетирая явные значения."""
    kwargs.setdefault('model', model)
    kwargs.setdefault('timeout', timeout)
    kwargs.setdefault('max_retries', max_retries)
    return {key: value for key, value in kwargs.items() if value is not None}


def _guarded_httpx2_clients(*, timeout: float, allow_private: bool) -> dict[str, Any]:
    """Собрать пару guarded-клиентов httpx2 для SDK OpenAI/Anthropic."""
    return {
        'http_client': http_factory.create_guarded_httpx2_client(timeout=timeout, allow_private=allow_private),
        'http_async_client': http_factory.create_guarded_httpx2_async_client(
            timeout=timeout,
            allow_private=allow_private,
        ),
    }


def _apply_guarded_httpx2_clients(
    common: dict[str, Any],
    *,
    guard_http: bool,
    allow_private: bool,
    timeout: float,
) -> None:
    """Подключить guarded-клиенты поверх собранных аргументов модели."""
    if guard_http:
        common.update(_guarded_httpx2_clients(timeout=timeout, allow_private=allow_private))


def _build_openai(  # noqa: PLR0913 - параметры зеркалят общий factory протокола
    *,
    model: str,
    base_url: str,
    api_key: SecretStr,
    timeout: float,
    max_retries: int,
    headers: Mapping[str, str] | None,
    kwargs: dict[str, Any],
    guard_http: bool,
    allow_private: bool,
) -> BaseChatModel:
    """Собрать `ChatOpenAI` для chat/completions или responses."""
    try:
        from langchain_openai import ChatOpenAI  # noqa: PLC0415 - ленивый импорт интеграции
    except ImportError as exc:
        raise ProviderNotInstalledError('langchain-openai', ChatProtocol.OPENAI_CHAT.value) from exc
    common: dict[str, Any] = {
        'model': model,
        'api_key': api_key,
        'timeout': timeout,
        'max_retries': max_retries,
    }
    if base_url.strip():
        common['base_url'] = base_url.strip()
    if headers:
        common['default_headers'] = dict(headers)
    common.update(kwargs)
    _apply_guarded_httpx2_clients(common, guard_http=guard_http, allow_private=allow_private, timeout=timeout)
    return cast(
        'BaseChatModel',
        ChatOpenAI(
            **_with_common(
                model=model,
                timeout=timeout,
                max_retries=max_retries,
                kwargs=common,
            )
        ),
    )


def _build_anthropic(  # noqa: PLR0913 - параметры зеркалят общий factory протокола
    *,
    model: str,
    base_url: str,
    api_key: SecretStr,
    timeout: float,
    max_retries: int,
    headers: Mapping[str, str] | None,
    kwargs: dict[str, Any],
    guard_http: bool,
    allow_private: bool,
) -> BaseChatModel:
    """Собрать нативный клиент Anthropic."""
    try:
        from langchain_anthropic import ChatAnthropic  # noqa: PLC0415 - ленивый импорт интеграции
    except ImportError as exc:
        raise ProviderNotInstalledError('langchain-anthropic', ChatProtocol.ANTHROPIC.value) from exc
    common: dict[str, Any] = {
        'model': model,
        'anthropic_api_key': api_key,
        'default_request_timeout': timeout,
        'max_retries': max_retries,
    }
    if base_url.strip():
        common['anthropic_api_url'] = base_url.strip()
    if headers:
        common['default_headers'] = dict(headers)
    common.update(kwargs)
    _apply_guarded_httpx2_clients(common, guard_http=guard_http, allow_private=allow_private, timeout=timeout)
    return cast(
        'BaseChatModel',
        ChatAnthropic(
            **_with_common(
                model=model,
                timeout=timeout,
                max_retries=max_retries,
                kwargs=common,
            )
        ),
    )


def _build_ollama(
    *,
    model: str,
    base_url: str,
    timeout: float,
    headers: Mapping[str, str] | None,
    kwargs: dict[str, Any],
    guard_http: bool,
    allow_private: bool,
) -> BaseChatModel:
    """Собрать `ChatOllama`; таймаут уходит в httpx `client_kwargs`."""
    try:
        from langchain_ollama import ChatOllama  # noqa: PLC0415 - ленивый импорт интеграции
    except ImportError as exc:
        raise ProviderNotInstalledError('langchain-ollama', ChatProtocol.OLLAMA.value) from exc
    client_kwargs: dict[str, Any] = {'timeout': timeout}
    if guard_http:
        # Ollama SDK сам создаёт httpx-клиенты; флаги и guarded-транспорт
        # передаются ему через kwargs, чтобы redirect/proxy-env были запрещены.
        client_kwargs.update({'follow_redirects': False, 'trust_env': False})
    common: dict[str, Any] = {
        'model': model,
        'client_kwargs': client_kwargs,
    }
    if guard_http:
        common['sync_client_kwargs'] = {
            'transport': http_factory.create_guarded_transport(allow_private=allow_private),
        }
        common['async_client_kwargs'] = {
            'transport': http_factory.create_guarded_async_transport(allow_private=allow_private),
        }
    if base_url.strip():
        common['base_url'] = base_url.strip()
    if headers:
        common['default_headers'] = dict(headers)
    _merge_ollama_kwargs(common, kwargs, timeout=timeout, guard_http=guard_http)
    return cast('BaseChatModel', ChatOllama(**common))


def _merge_ollama_kwargs(
    common: dict[str, Any],
    kwargs: Mapping[str, Any],
    *,
    timeout: float,
    guard_http: bool,
) -> None:
    """Слить `client_kwargs`/`sync_client_kwargs` профиля, сохраняя guarded-флаги."""
    for key, value in kwargs.items():
        if key == 'client_kwargs' and isinstance(value, Mapping):
            merged_client = {'timeout': timeout, **value}
            if guard_http:
                merged_client.update({'follow_redirects': False, 'trust_env': False})
            common['client_kwargs'] = merged_client
        elif guard_http and key in {'sync_client_kwargs', 'async_client_kwargs'} and isinstance(value, Mapping):
            common[key] = {**value, 'transport': common[key]['transport']}
        elif value is not None:
            common[key] = value
