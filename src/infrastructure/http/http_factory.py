"""Фабрика HTTP-клиентов для внешних сервисов.

Все дефолты (таймаут, число попыток, backoff, джиттер, ретраебельные статусы,
пул соединений) берутся из `HttpConfig` (env `HTTP_*`).
Явные аргументы вызова всегда перебивают конфигурацию.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
from httpx_retries import Retry, RetryTransport

from src.infrastructure.http.settings import RETRY_EXCEPTIONS, HttpConfig

if TYPE_CHECKING:
    import ssl
    from collections.abc import Iterable

    from httpx import AsyncClient, Limits, Timeout

type TimeoutTypes = float | tuple[float | None, float | None, float | None, float | None] | Timeout | None


def create_async_http_factory(  # noqa: PLR0913
    *,
    base_url: str,
    limits: Limits | None = None,
    timeout: TimeoutTypes = None,
    retry_exceptions: Iterable[type[Exception]] | None = None,
    attempts: int | None = None,
    backoff_factor: float | None = None,
    jitter_factor: float | None = None,
    verify: bool | ssl.SSLContext | None = None,
    headers: dict[str, str] | None = None,
    config: HttpConfig | None = None,
) -> AsyncClient:
    """Создаёт `AsyncClient` c поддержкой повторных попыток (retries).

    Args:
        base_url: Базовый URL сервиса.
        timeout: Таймауты клиента; может быть числом (секунды), кортежем из четырёх таймаутов
            (connect, read, write, pool) или объектом `httpx.Timeout`.
        retry_exceptions: Список исключений, при которых выполняются повторы.
        attempts: Общее число попыток (включая первую).
        backoff_factor: Фактор экспоненциальной задержки между попытками.
        jitter_factor: Дополнительный коэффициент джиттера для рандомизации задержек (опционально).
        verify: Флаг проверки SSL-сертификата.
        limits: Ограничения пула соединений.
        headers: Дополнительные заголовки по умолчанию для всех запросов.
        config: Готовый конфиг HTTP-слоя; при `None` — `HttpConfig.load()`.

    Returns:
        Экземпляр `httpx.AsyncClient` c настроенными ретраями.
    """
    settings = config or HttpConfig.load()

    return make_retrying_async_client(
        base_url=base_url,
        timeout=settings.timeout if timeout is None else timeout,
        attempts=settings.attempts if attempts is None else attempts,
        backoff_factor=settings.backoff_factor if backoff_factor is None else backoff_factor,
        retry_on_exceptions=retry_exceptions or RETRY_EXCEPTIONS,
        retry_statuses=settings.retry_statuses,
        verify=settings.verify_ssl if verify is None else verify,
        jitter_factor=settings.jitter_factor if jitter_factor is None else jitter_factor,
        limits=settings.httpx_limits() if limits is None else limits,
        headers=headers,
    )


def make_retrying_async_client(  # noqa: PLR0913
    *,
    base_url: str,
    timeout: TimeoutTypes,
    attempts: int,
    backoff_factor: float,
    jitter_factor: float,
    limits: Limits,
    retry_statuses: Iterable[int] | None = None,
    retry_on_exceptions: Iterable[type[Exception]] | None = None,
    verify: bool | str | ssl.SSLContext = True,
    headers: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    """Создаёт httpx.AsyncClient с поддержкой экспоненциальных ретраев.

    Клиент автоматически повторяет запросы при возникновении исключений или
    ответах с определёнными HTTP-статусами, используя экспоненциальную стратегию задержек.

    Args:
        base_url: Базовый URL сервиса, к которому выполняются запросы.
        timeout: Максимальное время ожидания ответа, в секундах.
        attempts: Общее количество попыток (включая первую), по умолчанию 3.
        backoff_factor: Базовый множитель для расчёта задержки между попытками.
                        Пример: при 0.5 задержки будут 0.5s, 1s, 2s и т.д.
        retry_statuses: Набор HTTP-статусов, при которых будет выполнен повтор запроса.
                  Если не указано, используется {502, 503, 504, 429}.
        retry_on_exceptions: Список типов исключений, при которых выполняется повтор.
        verify: Включает или отключает проверку SSL-сертификатов. Может быть:
                - `True`: включить проверку (по умолчанию);
                - `False`: отключить проверку;
                - `str`: путь к пользовательскому CA-файлу.
        jitter_factor: Случайная задержка между повторрными запросами.
        limits: Ограничения пула соединений.
        headers: Дополнительные заголовки по умолчанию для всех запросов.

    Returns:
        Сконфигурированный aсинхронный HTTP-клиент с поддержкой повторный запросов.

    Raises:
        ValueError: Если `attempts < 1`, `backoff_factor < 0` или `timeout` не положительное число.
    """
    if attempts < 1:
        raise ValueError('attempts must be >= 1')
    if backoff_factor < 0:
        raise ValueError('backoff_factor must be >= 0')
    if isinstance(timeout, (int | float)) and timeout <= 0:
        raise ValueError('timeout must be a positive number')

    status_forcelist = frozenset(retry_statuses) if retry_statuses is not None else HttpConfig.load().retry_statuses

    retry = Retry(
        total=attempts,
        backoff_factor=backoff_factor,
        status_forcelist=status_forcelist,
        retry_on_exceptions=retry_on_exceptions,
        backoff_jitter=jitter_factor,
        respect_retry_after_header=True,
    )

    async_transport = httpx.AsyncHTTPTransport(verify=verify)
    retry_transport = RetryTransport(transport=async_transport, retry=retry)

    return httpx.AsyncClient(
        base_url=base_url,
        timeout=timeout,
        transport=retry_transport,
        limits=limits,
        headers=headers,
    )


def create_http_factory(  # noqa: PLR0913
    *,
    base_url: str,
    timeout: float | None = None,
    retry_exceptions: Iterable[type[Exception]] | None = None,
    attempts: int | None = None,
    backoff_factor: float | None = None,
    jitter_factor: float | None = None,
    verify: bool | ssl.SSLContext | None = None,
    limits: Limits | None = None,
    headers: dict[str, str] | None = None,
    config: HttpConfig | None = None,
) -> httpx.Client:
    """Создаёт синхронный `httpx.Client` с поддержкой ретраев.

    Args:
        base_url: Базовый URL сервиса.
        timeout: Таймаут клиента в секундах.
        retry_exceptions: Список исключений, при которых выполнять повторы.
        attempts: Общее число попыток (включая первоначальную).
        backoff_factor: Коэффициент экспоненциальной задержки между повторами.
        jitter_factor: Дополнительный коэффициент джиттера для рандомизации задержек (опционально).
        verify: Флаг проверки SSL-сертификата (`True`/`False` или путь к CA).
        limits: Ограничения пула соединений.
        headers: Дополнительные заголовки по умолчанию для всех запросов.
        config: Готовый конфиг HTTP-слоя; при `None` — `HttpConfig.load()`.

    Returns:
        httpx.Client: Сконфигурированный клиент с ретраящим транспортом.
    """
    settings = config or HttpConfig.load()

    return make_retrying_client(
        base_url=base_url,
        timeout=settings.timeout if timeout is None else timeout,
        attempts=settings.attempts if attempts is None else attempts,
        backoff_factor=settings.backoff_factor if backoff_factor is None else backoff_factor,
        retry_on_exceptions=retry_exceptions or RETRY_EXCEPTIONS,
        retry_statuses=settings.retry_statuses,
        verify=settings.verify_ssl if verify is None else verify,
        jitter_factor=settings.jitter_factor if jitter_factor is None else jitter_factor,
        limits=settings.httpx_limits() if limits is None else limits,
        headers=headers,
    )


def make_retrying_client(  # noqa: PLR0913
    *,
    base_url: str,
    timeout: TimeoutTypes,
    attempts: int,
    backoff_factor: float,
    jitter_factor: float,
    limits: Limits,
    retry_statuses: Iterable[int] | None = None,
    retry_on_exceptions: Iterable[type[Exception]] | None = None,
    verify: bool | str | ssl.SSLContext = True,
    headers: dict[str, str] | None = None,
) -> httpx.Client:
    """Создаeт синхронный httpx.Client с ретраями и экспоненциальным backoff.

    Клиент автоматически выполняет повторы при выбранных HTTP-статусах и/или
    исключениях, используя экспоненциальную схему задержек между попытками.

    Args:
        base_url: Базовый URL, к которому выполняются запросы.
        timeout: Таймаут запроса в секундах (должен быть положительным числом).
        attempts: Общее число попыток (включая первоначальную).
        backoff_factor: Множитель задержки между попытками (например, 0.5 → 0.5s, 1s, 2s, ...).
        retry_statuses: HTTP-статусы, при которых выполняется повтор; по умолчанию {429, 502, 503, 504}.
        retry_on_exceptions: Типы исключений, при которых выполнять повтор.
        verify: Управление проверкой SSL-сертификатов:
            - `True`: включить проверку (по умолчанию),
            - `False`: отключить проверку,
            - `str`: путь к пользовательскому CA-файлу.
        jitter_factor: Случайная задержка между повторрными запросами.
        limits: Ограничения пула соединений.
        headers: Дополнительные заголовки по умолчанию для всех запросов.

    Returns:
        Сконфигурированный синхронный HTTP-клиент с поддержкой повторный запросов.
    """
    if attempts < 1:
        raise ValueError('attempts must be >= 1')
    if backoff_factor < 0:
        raise ValueError('backoff_factor must be >= 0')
    if not isinstance(timeout, (int | float)) or timeout <= 0:
        raise ValueError('timeout must be a positive number')

    status_forcelist = frozenset(retry_statuses) if retry_statuses is not None else HttpConfig.load().retry_statuses

    retry = Retry(
        total=attempts,
        backoff_factor=backoff_factor,
        status_forcelist=status_forcelist,
        retry_on_exceptions=retry_on_exceptions,
        backoff_jitter=jitter_factor,
        respect_retry_after_header=True,
    )

    sync_transport = httpx.HTTPTransport(verify=verify)
    retry_transport = RetryTransport(transport=sync_transport, retry=retry)

    return httpx.Client(
        base_url=base_url,
        timeout=timeout,
        transport=retry_transport,
        limits=limits,
        headers=headers,
    )
