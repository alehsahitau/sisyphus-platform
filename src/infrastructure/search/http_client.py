"""HTTP-клиент поисковых провайдеров на общей фабрике `http_factory`.

Поиск — чтение через `POST /search`: метод добавляется в `allowed_methods`,
статусы берутся из `HttpConfig` (`retry_statuses`) плюс транзиентный `500`
провайдера. Общий RetryTransport фабрики считает `attempts` как общее число
попыток (`total = attempts - 1`), сохраняет `trust_env=False` и пул соединений.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.infrastructure.http.http_factory import create_async_http_factory
from src.infrastructure.http.settings import RETRY_EXCEPTIONS

if TYPE_CHECKING:
    from collections.abc import Mapping

    import httpx

    from src.infrastructure.http.settings import HttpConfig

__all__ = ['build_search_http_client']

#: `Exa /search` — идемпотентное чтение, но транспортным методом выбран POST.
_SEARCH_METHODS = ('POST',)

#: Дополнительный транзиентный статус Exa сверх `HttpConfig.retry_statuses`.
_SEARCH_EXTRA_RETRY_STATUSES = frozenset({500})


def build_search_http_client(
    *,
    base_url: str,
    config: HttpConfig,
    headers: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Собрать `AsyncClient` с ретраями и лимитами из `HttpConfig`.

    Args:
        base_url: HTTPS-endpoint поискового API.
        config: Общая HTTP-политика слоя.
        headers: Заголовки запроса (например, авторизация провайдера).
        transport: Тестовый транспорт; production получает TLS-транспорт с пулом.

    Returns:
        Клиент с повторами по статусам/исключениям и `trust_env=False`, чтобы
        прокси-переменные окружения не перехватывали запросы с ключом.
    """
    return create_async_http_factory(
        base_url=base_url,
        timeout=config.timeout,
        attempts=config.attempts,
        backoff_factor=config.backoff_factor,
        jitter_factor=config.jitter_factor,
        retry_statuses=frozenset(config.retry_statuses),
        extra_retry_statuses=_SEARCH_EXTRA_RETRY_STATUSES,
        retry_exceptions=RETRY_EXCEPTIONS,
        verify=config.verify_ssl,
        limits=config.httpx_limits(),
        headers=headers,
        allowed_methods=_SEARCH_METHODS,
        trust_env=False,
        config=config,
        transport=transport,
    )
