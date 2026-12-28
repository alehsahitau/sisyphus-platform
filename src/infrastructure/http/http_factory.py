"""Фабрики HTTP-клиентов для внешних сервисов.

Политика (таймаут, число попыток, backoff, джиттер, ретраебельные статусы, пул
соединений, TLS) берётся из `HttpConfig` (`HTTP_*`). Явные аргументы вызова
перебивают конфигурацию.

Три режима:
    * `retrying` — общий пул и ретраи по статусам/исключениям;
    * `single_shot` — ровно один запрос без ретраеющего транспорта (write- или
      диагностический вызов, где повтор искажает исход);
    * `guarded` — `single_shot` с запретом redirect'ов и proxy-env: boundary
      клиентов, которые сами проверяют каждый шаг SSRF-гардом.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

import httpx
from httpx_retries import Retry, RetryTransport

from src.infrastructure.http.settings import (
    DEFAULT_TIMEOUT_SEC,
    RETRY_EXCEPTIONS,
    HttpConfig,
)
from src.infrastructure.http.transport_guard import (
    GuardedHttpx2AsyncClient,
    GuardedHttpx2AsyncTransport,
    GuardedHttpx2Client,
    GuardedHttpx2Transport,
    GuardedHttpxAsyncTransport,
    GuardedHttpxSyncTransport,
)

if TYPE_CHECKING:
    import ssl
    from collections.abc import Iterable, Mapping
    from typing import Any

    import httpx2
    from httpx import AsyncBaseTransport, AsyncClient, BaseTransport, Client, Limits, Timeout

type TimeoutTypes = float | tuple[float | None, float | None, float | None, float | None] | Timeout | None

#: Значение по умолчанию для `trust_env`: proxy-env не должен подменять
#: внешние интеграции и обходить их TLS/SSRF-инварианты.
_DEFAULT_TRUST_ENV: Final[bool] = False


def _async_transport(*, verify: bool | str | ssl.SSLContext, limits: Limits | None) -> httpx.AsyncHTTPTransport:
    """Создать сетевой транспорт с пулом, не передавая `None` в httpx."""
    if limits is None:
        return httpx.AsyncHTTPTransport(verify=verify)
    return httpx.AsyncHTTPTransport(verify=verify, limits=limits)


def _sync_transport(*, verify: bool | str | ssl.SSLContext, limits: Limits | None) -> httpx.HTTPTransport:
    """Создать синхронный сетевой транспорт с пулом, не передавая `None` в httpx."""
    if limits is None:
        return httpx.HTTPTransport(verify=verify)
    return httpx.HTTPTransport(verify=verify, limits=limits)


class _EmptyStatusRetry(Retry):
    """Retry с пустым `status_forcelist` остаётся без повторов по статусу.

    `httpx-retries` заменяет falsy-набор дефолтными 429/502/503/504, в том
    числе при `copy_with`/`increment`, поэтому пустой конфиг сохраняется явно.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.status_forcelist = frozenset()


def _build_retry(
    *,
    attempts: int,
    backoff_factor: float,
    jitter_factor: float,
    status_forcelist: frozenset[int],
    retry_on_exceptions: Iterable[type[Exception]] | None,
    allowed_methods: Iterable[str] | None = None,
) -> Retry:
    """Собрать `Retry` с `total = attempts - 1` (SDK считает только ретраи)."""
    retry_cls: type[Retry] = _EmptyStatusRetry if not status_forcelist else Retry
    return retry_cls(
        total=attempts - 1,
        allowed_methods=allowed_methods,
        backoff_factor=backoff_factor,
        status_forcelist=status_forcelist,
        retry_on_exceptions=retry_on_exceptions,
        backoff_jitter=jitter_factor,
        respect_retry_after_header=True,
    )


def _validate_retry_arguments(*, attempts: int, backoff_factor: float, jitter_factor: float) -> None:
    """Проверить общие ограничения ретраельной политики."""
    if attempts < 1:
        raise ValueError('attempts must be >= 1')
    if backoff_factor < 0:
        raise ValueError('backoff_factor must be >= 0')
    if not 0 <= jitter_factor <= 1:
        raise ValueError('jitter_factor must be between 0 and 1')


def create_async_http_factory(  # noqa: PLR0913
    *,
    base_url: str,
    limits: Limits | None = None,
    timeout: TimeoutTypes = None,
    retry_exceptions: Iterable[type[Exception]] | None = None,
    attempts: int | None = None,
    backoff_factor: float | None = None,
    jitter_factor: float | None = None,
    verify: bool | str | ssl.SSLContext | None = None,
    headers: Mapping[str, str] | None = None,
    config: HttpConfig | None = None,
    retry_statuses: Iterable[int] | None = None,
    extra_retry_statuses: Iterable[int] = (),
    allowed_methods: Iterable[str] | None = None,
    trust_env: bool = _DEFAULT_TRUST_ENV,
    follow_redirects: bool = False,
    transport: AsyncBaseTransport | None = None,
) -> AsyncClient:
    """Создать асинхронный клиент с ретраями из `HttpConfig` и явных аргументов."""
    settings = config or HttpConfig.load()
    resolved_statuses = frozenset(settings.retry_statuses if retry_statuses is None else retry_statuses) | frozenset(
        extra_retry_statuses
    )

    return make_retrying_async_client(
        base_url=base_url,
        timeout=settings.timeout if timeout is None else timeout,
        attempts=settings.attempts if attempts is None else attempts,
        backoff_factor=settings.backoff_factor if backoff_factor is None else backoff_factor,
        retry_on_exceptions=RETRY_EXCEPTIONS if retry_exceptions is None else retry_exceptions,
        retry_statuses=resolved_statuses,
        verify=settings.verify_ssl if verify is None else verify,
        jitter_factor=settings.jitter_factor if jitter_factor is None else jitter_factor,
        limits=settings.httpx_limits() if limits is None else limits,
        headers=headers,
        allowed_methods=allowed_methods,
        trust_env=trust_env,
        follow_redirects=follow_redirects,
        transport=transport,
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
    headers: Mapping[str, str] | None = None,
    allowed_methods: Iterable[str] | None = None,
    trust_env: bool = _DEFAULT_TRUST_ENV,
    follow_redirects: bool = False,
    transport: AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Создать `httpx.AsyncClient` с ретраельным транспортом и общим пулом.

    Raises:
        ValueError: Если `attempts < 1`, отрицательный backoff, джиттер вне
            `0..1` или не положительный числовой `timeout`.
    """
    _validate_retry_arguments(attempts=attempts, backoff_factor=backoff_factor, jitter_factor=jitter_factor)
    if isinstance(timeout, (int | float)) and timeout <= 0:
        raise ValueError('timeout must be a positive number')

    status_forcelist = frozenset(retry_statuses) if retry_statuses is not None else HttpConfig.load().retry_statuses

    retry = _build_retry(
        attempts=attempts,
        backoff_factor=backoff_factor,
        jitter_factor=jitter_factor,
        status_forcelist=status_forcelist,
        retry_on_exceptions=retry_on_exceptions,
        allowed_methods=allowed_methods,
    )

    async_transport = transport if transport is not None else httpx.AsyncHTTPTransport(verify=verify, limits=limits)
    retry_transport = RetryTransport(transport=async_transport, retry=retry)

    return httpx.AsyncClient(
        base_url=base_url,
        timeout=timeout,
        transport=retry_transport,
        limits=limits,
        headers=dict(headers) if headers else None,
        trust_env=trust_env,
        follow_redirects=follow_redirects,
    )


def create_http_factory(  # noqa: PLR0913
    *,
    base_url: str,
    timeout: float | None = None,
    retry_exceptions: Iterable[type[Exception]] | None = None,
    attempts: int | None = None,
    backoff_factor: float | None = None,
    jitter_factor: float | None = None,
    verify: bool | str | ssl.SSLContext | None = None,
    limits: Limits | None = None,
    headers: Mapping[str, str] | None = None,
    config: HttpConfig | None = None,
    retry_statuses: Iterable[int] | None = None,
    extra_retry_statuses: Iterable[int] = (),
    allowed_methods: Iterable[str] | None = None,
    trust_env: bool = _DEFAULT_TRUST_ENV,
    follow_redirects: bool = False,
    transport: BaseTransport | None = None,
) -> Client:
    """Создать синхронный клиент с ретраями из `HttpConfig` и явных аргументов."""
    settings = config or HttpConfig.load()
    resolved_statuses = frozenset(settings.retry_statuses if retry_statuses is None else retry_statuses) | frozenset(
        extra_retry_statuses
    )

    return make_retrying_client(
        base_url=base_url,
        timeout=settings.timeout if timeout is None else timeout,
        attempts=settings.attempts if attempts is None else attempts,
        backoff_factor=settings.backoff_factor if backoff_factor is None else backoff_factor,
        retry_on_exceptions=RETRY_EXCEPTIONS if retry_exceptions is None else retry_exceptions,
        retry_statuses=resolved_statuses,
        verify=settings.verify_ssl if verify is None else verify,
        jitter_factor=settings.jitter_factor if jitter_factor is None else jitter_factor,
        limits=settings.httpx_limits() if limits is None else limits,
        headers=headers,
        allowed_methods=allowed_methods,
        trust_env=trust_env,
        follow_redirects=follow_redirects,
        transport=transport,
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
    headers: Mapping[str, str] | None = None,
    allowed_methods: Iterable[str] | None = None,
    trust_env: bool = _DEFAULT_TRUST_ENV,
    follow_redirects: bool = False,
    transport: BaseTransport | None = None,
) -> httpx.Client:
    """Создать синхронный `httpx.Client` с ретраельным транспортом и пулом.

    Raises:
        ValueError: Если `attempts < 1`, отрицательный backoff, джиттер вне
            `0..1` или `timeout` не положительное число.
    """
    _validate_retry_arguments(attempts=attempts, backoff_factor=backoff_factor, jitter_factor=jitter_factor)
    if not isinstance(timeout, (int | float)) or timeout <= 0:
        raise ValueError('timeout must be a positive number')

    status_forcelist = frozenset(retry_statuses) if retry_statuses is not None else HttpConfig.load().retry_statuses

    retry = _build_retry(
        attempts=attempts,
        backoff_factor=backoff_factor,
        jitter_factor=jitter_factor,
        status_forcelist=status_forcelist,
        retry_on_exceptions=retry_on_exceptions,
        allowed_methods=allowed_methods,
    )

    sync_transport = transport if transport is not None else httpx.HTTPTransport(verify=verify, limits=limits)
    retry_transport = RetryTransport(transport=sync_transport, retry=retry)

    return httpx.Client(
        base_url=base_url,
        timeout=timeout,
        transport=retry_transport,
        limits=limits,
        headers=dict(headers) if headers else None,
        trust_env=trust_env,
        follow_redirects=follow_redirects,
    )


def _validate_single_shot_timeout(timeout: TimeoutTypes) -> None:
    """Проверить числовой таймаут одиночного клиента до создания транспорта."""
    if isinstance(timeout, (int | float)) and timeout <= 0:
        raise ValueError('timeout must be a positive number')


def create_single_shot_async_client(
    *,
    base_url: str = '',
    timeout: TimeoutTypes = None,
    headers: Mapping[str, str] | None = None,
    verify: bool | str | ssl.SSLContext = True,
    trust_env: bool = _DEFAULT_TRUST_ENV,
    follow_redirects: bool = False,
    limits: Limits | None = None,
    transport: AsyncBaseTransport | None = None,
) -> AsyncClient:
    """Создать `AsyncClient` без ретраеющего транспорта (ровно одна попытка)."""
    resolved_timeout: TimeoutTypes = DEFAULT_TIMEOUT_SEC if timeout is None else timeout
    _validate_single_shot_timeout(resolved_timeout)
    async_transport = transport if transport is not None else _async_transport(verify=verify, limits=limits)
    client_kwargs: dict[str, Any] = {
        'base_url': base_url,
        'timeout': resolved_timeout,
        'transport': async_transport,
        'headers': dict(headers) if headers else None,
        'trust_env': trust_env,
        'follow_redirects': follow_redirects,
    }
    if limits is not None:
        client_kwargs['limits'] = limits
    return httpx.AsyncClient(**client_kwargs)


def create_guarded_async_client(
    *,
    base_url: str = '',
    timeout: TimeoutTypes = None,
    headers: Mapping[str, str] | None = None,
    verify: bool | str | ssl.SSLContext = True,
    limits: Limits | None = None,
    transport: AsyncBaseTransport | None = None,
) -> AsyncClient:
    """Создать одиночный клиент для SSRF-границы: без redirect'ов и proxy-env."""
    return create_single_shot_async_client(
        base_url=base_url,
        timeout=timeout,
        headers=headers,
        verify=verify,
        trust_env=False,
        follow_redirects=False,
        limits=limits,
        transport=transport,
    )


def create_single_shot_client(
    *,
    base_url: str = '',
    timeout: float | None = None,
    headers: Mapping[str, str] | None = None,
    verify: bool | str | ssl.SSLContext = True,
    trust_env: bool = _DEFAULT_TRUST_ENV,
    follow_redirects: bool = False,
    limits: Limits | None = None,
    transport: BaseTransport | None = None,
) -> Client:
    """Создать синхронный клиент без ретраеющего транспорта."""
    resolved_timeout = DEFAULT_TIMEOUT_SEC if timeout is None else timeout
    if not isinstance(resolved_timeout, (int | float)) or resolved_timeout <= 0:
        raise ValueError('timeout must be a positive number')
    sync_transport = transport if transport is not None else _sync_transport(verify=verify, limits=limits)
    client_kwargs: dict[str, Any] = {
        'base_url': base_url,
        'timeout': resolved_timeout,
        'transport': sync_transport,
        'headers': dict(headers) if headers else None,
        'trust_env': trust_env,
        'follow_redirects': follow_redirects,
    }
    if limits is not None:
        client_kwargs['limits'] = limits
    return httpx.Client(**client_kwargs)


def create_guarded_client(
    *,
    base_url: str = '',
    timeout: float | None = None,
    headers: Mapping[str, str] | None = None,
    verify: bool | str | ssl.SSLContext = True,
    limits: Limits | None = None,
    transport: BaseTransport | None = None,
) -> Client:
    """Создать синхронный одиночный клиент для SSRF-границы."""
    return create_single_shot_client(
        base_url=base_url,
        timeout=timeout,
        headers=headers,
        verify=verify,
        trust_env=False,
        follow_redirects=False,
        limits=limits,
        transport=transport,
    )


def create_guarded_transport(
    *,
    allow_private: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    limits: Limits | None = None,
) -> BaseTransport:
    """Создать синхронный guarded-транспорт для классического httpx."""
    return GuardedHttpxSyncTransport(allow_private=allow_private, verify=verify, limits=limits)


def create_guarded_async_transport(
    *,
    allow_private: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    limits: Limits | None = None,
) -> AsyncBaseTransport:
    """Создать асинхронный guarded-транспорт для классического httpx."""
    return GuardedHttpxAsyncTransport(allow_private=allow_private, verify=verify, limits=limits)


def create_guarded_httpx2_transport(
    *,
    allow_private: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    limits: httpx2.Limits | None = None,
) -> httpx2.BaseTransport:
    """Создать синхронный guarded-транспорт для httpx2 (SDK OpenAI/Anthropic)."""
    return GuardedHttpx2Transport(allow_private=allow_private, verify=verify, limits=limits)


def create_guarded_httpx2_async_transport(
    *,
    allow_private: bool = False,
    verify: bool | str | ssl.SSLContext = True,
    limits: httpx2.Limits | None = None,
) -> httpx2.AsyncBaseTransport:
    """Создать асинхронный guarded-транспорт для httpx2."""
    return GuardedHttpx2AsyncTransport(allow_private=allow_private, verify=verify, limits=limits)


def create_guarded_httpx2_client(
    *,
    base_url: str = '',
    timeout: float | None = None,
    headers: Mapping[str, str] | None = None,
    verify: bool | str | ssl.SSLContext = True,
    limits: httpx2.Limits | None = None,
    allow_private: bool = False,
    transport: httpx2.BaseTransport | None = None,
) -> httpx2.Client:
    """Создать guarded-клиент httpx2 без redirect'ов и proxy-env."""
    resolved_timeout = DEFAULT_TIMEOUT_SEC if timeout is None else timeout
    _validate_single_shot_timeout(resolved_timeout)
    resolved_transport = (
        transport
        if transport is not None
        else create_guarded_httpx2_transport(allow_private=allow_private, verify=verify, limits=limits)
    )
    client_kwargs: dict[str, Any] = {
        'base_url': base_url,
        'timeout': resolved_timeout,
        'transport': resolved_transport,
        'headers': dict(headers) if headers else None,
        'trust_env': False,
        'follow_redirects': False,
    }
    if limits is not None:
        client_kwargs['limits'] = limits
    return GuardedHttpx2Client(**client_kwargs)


def create_guarded_httpx2_async_client(
    *,
    base_url: str = '',
    timeout: float | None = None,
    headers: Mapping[str, str] | None = None,
    verify: bool | str | ssl.SSLContext = True,
    limits: httpx2.Limits | None = None,
    allow_private: bool = False,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> httpx2.AsyncClient:
    """Создать асинхронный guarded-клиент httpx2 без redirect'ов и proxy-env."""
    resolved_timeout = DEFAULT_TIMEOUT_SEC if timeout is None else timeout
    _validate_single_shot_timeout(resolved_timeout)
    resolved_transport = (
        transport
        if transport is not None
        else create_guarded_httpx2_async_transport(allow_private=allow_private, verify=verify, limits=limits)
    )
    client_kwargs: dict[str, Any] = {
        'base_url': base_url,
        'timeout': resolved_timeout,
        'transport': resolved_transport,
        'headers': dict(headers) if headers else None,
        'trust_env': False,
        'follow_redirects': False,
    }
    if limits is not None:
        client_kwargs['limits'] = limits
    return GuardedHttpx2AsyncClient(**client_kwargs)
