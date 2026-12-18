"""Строгая сертификация модели для provider-native поиска инструментов.

Native tool search отправляет отложенные схемы инструментов на сторону
провайдера. Поэтому сертифицируется только прямой официальный клиент:
подкласс, шлюз, OpenAI-совместимый прокси, кастомные заголовки или endpoint
не дают гарантии, что серверный поиск поддержан и не меняет egress.
"""

from __future__ import annotations

from collections.abc import Mapping
from importlib.util import find_spec
from typing import Any, Literal

type NativeToolSearchProvider = Literal['openai', 'anthropic']

#: Официальные endpoint'ы прямых провайдеров (без завершающего слэша).
_OPENAI_BASE_URLS = frozenset({'https://api.openai.com/v1'})
_ANTHROPIC_BASE_URLS = frozenset({'https://api.anthropic.com'})


def _normalize_url(value: Any) -> str | None:
    """Привести URL к сравнимому виду; пустое значение означает «по умолчанию»."""
    if value is None:
        return None
    text = str(value).strip().rstrip('/')
    return text or None


def _mapping_empty(value: Any) -> bool:
    """Проверить, что заголовков/query-параметров нет или они пусты."""
    if value is None:
        return True
    if isinstance(value, Mapping):
        return len(value) == 0
    return False


def _truthy(value: Any) -> bool:
    """Проверить наличие настройки, не полагаясь на её тип."""
    if value is None:
        return False
    try:
        return bool(value)
    except Exception:  # noqa: BLE001 - экзотический объект считаем заданной настройкой
        return True


def _client_base_url(client: Any) -> str | None:
    """Достать фактический endpoint SDK-клиента, если он наблюдаем."""
    if client is None:
        return None
    base = getattr(client, 'base_url', None)
    return _normalize_url(base)


def _openai_clean_settings(model: Any) -> bool:
    """Проверить отсутствие custom-настроек, меняющих endpoint или заголовки."""
    if _truthy(getattr(model, 'openai_proxy', None)):
        return False
    if _truthy(getattr(model, '_langsmith_gateway_headers', None)):
        return False
    if not _mapping_empty(getattr(model, 'default_headers', None)):
        return False
    if not _mapping_empty(getattr(model, 'default_query', None)):
        return False
    return not any(getattr(model, name, None) is not None for name in ('http_client', 'http_async_client'))


def _openai_clients_direct(model: Any) -> bool:
    """Проверить, что созданные/переданные SDK-клиенты ходят на official endpoint."""
    for client_name, root_name in (('client', 'root_client'), ('async_client', 'root_async_client')):
        client = getattr(model, client_name, None)
        if client is None:
            continue
        root = getattr(model, root_name, None)
        # Клиент без наблюдаемого official endpoint — либо подмена, либо env-прокси.
        if root is None or _client_base_url(root) not in _OPENAI_BASE_URLS:
            return False
    for root_name in ('root_client', 'root_async_client'):
        root = getattr(model, root_name, None)
        if root is not None and _client_base_url(root) not in _OPENAI_BASE_URLS:
            return False
    return True


def _is_direct_openai(model: Any) -> bool:
    """Прямой `ChatOpenAI` на официальном endpoint без прокси и заголовков."""
    if not _openai_clean_settings(model):
        return False
    base = _normalize_url(getattr(model, 'openai_api_base', None))
    if base is not None and base not in _OPENAI_BASE_URLS:
        return False
    return _openai_clients_direct(model)


def _anthropic_clean_settings(model: Any) -> bool:
    """Проверить отсутствие custom-настроек, клиентов и альтернативных credentials."""
    if _truthy(getattr(model, 'anthropic_proxy', None)):
        return False
    if _truthy(getattr(model, '_langsmith_gateway_headers', None)):
        return False
    if not _mapping_empty(getattr(model, 'default_headers', None)):
        return False
    blocked = (
        'client',
        'async_client',
        'http_client',
        'http_async_client',
        'anthropic_auth_token',
        'credentials',
    )
    return not any(getattr(model, name, None) is not None for name in blocked)


def _is_direct_anthropic(model: Any) -> bool:
    """Прямой `ChatAnthropic` на официальном endpoint без прокси и клиентов."""
    if not _anthropic_clean_settings(model):
        return False
    base = _normalize_url(getattr(model, 'anthropic_api_url', None))
    return base is None or base in _ANTHROPIC_BASE_URLS


def _provider_classes() -> tuple[type[Any] | None, type[Any] | None]:
    """Лениво импортировать прямые классы провайдеров (интеграции тяжёлые)."""
    openai_cls: type[Any] | None = None
    anthropic_cls: type[Any] | None = None
    if find_spec('langchain_openai') is not None:
        from langchain_openai import ChatOpenAI  # noqa: PLC0415 - ленивый импорт интеграции

        openai_cls = ChatOpenAI
    if find_spec('langchain_anthropic') is not None:
        from langchain_anthropic import ChatAnthropic  # noqa: PLC0415 - ленивый импорт интеграции

        anthropic_cls = ChatAnthropic
    return openai_cls, anthropic_cls


def native_tool_search_provider(model: Any) -> NativeToolSearchProvider | None:
    """Вернуть провайдера, если модель сертифицирована для native tool search.

    Сертификат выдаётся только точным классам `ChatOpenAI`/`ChatAnthropic`
    (не подклассам) на официальном endpoint или без явного endpoint, без
    custom-заголовков, query-параметров, прокси, собственных HTTP/SDK клиентов
    и альтернативных credentials (`anthropic_auth_token`/`credentials`).
    OpenRouter, vLLM, Ollama, Mistral, DeepSeek и OpenAI-совместимые шлюзы
    отвергаются, потому что native-поиск у них не гарантирован.

    Args:
        model: Текущая модель запроса; `None` не сертифицируется.

    Returns:
        `'openai'`, `'anthropic'` или `None`.
    """
    if model is None:
        return None
    openai_cls, anthropic_cls = _provider_classes()
    model_cls = type(model)
    if openai_cls is not None and model_cls is openai_cls:
        return 'openai' if _is_direct_openai(model) else None
    if anthropic_cls is not None and model_cls is anthropic_cls:
        return 'anthropic' if _is_direct_anthropic(model) else None
    return None


__all__ = ['NativeToolSearchProvider', 'native_tool_search_provider']
