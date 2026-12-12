"""HTTP-слой: фабрики клиентов с ретраями и настройки HTTP-слоя."""

from src.infrastructure.http.http_factory import (
    create_async_http_factory,
    create_http_factory,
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
    'create_http_factory',
    'make_retrying_async_client',
    'make_retrying_client',
]
