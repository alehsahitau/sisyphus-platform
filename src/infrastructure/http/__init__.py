"""HTTP-слой: фабрики клиентов с ретраями, одиночных и guarded-клиентов."""

from src.infrastructure.http.http_factory import (
    create_async_http_factory,
    create_guarded_async_client,
    create_guarded_async_transport,
    create_guarded_client,
    create_guarded_httpx2_async_client,
    create_guarded_httpx2_async_transport,
    create_guarded_httpx2_client,
    create_guarded_httpx2_transport,
    create_guarded_transport,
    create_http_factory,
    create_single_shot_async_client,
    create_single_shot_client,
    make_retrying_async_client,
    make_retrying_client,
)
from src.infrastructure.http.settings import (
    RETRY_EXCEPTIONS,
    HttpConfig,
    HttpLimitsSection,
)

__all__ = [
    'RETRY_EXCEPTIONS',
    'HttpConfig',
    'HttpLimitsSection',
    'create_async_http_factory',
    'create_guarded_async_client',
    'create_guarded_async_transport',
    'create_guarded_client',
    'create_guarded_httpx2_async_client',
    'create_guarded_httpx2_async_transport',
    'create_guarded_httpx2_client',
    'create_guarded_httpx2_transport',
    'create_guarded_transport',
    'create_http_factory',
    'create_single_shot_async_client',
    'create_single_shot_client',
    'make_retrying_async_client',
    'make_retrying_client',
]
