"""Проверка доступности коллектора перед регистрацией провайдера.

Модуль отвечает на один вопрос: есть ли куда отправлять спаны. OTLP-exporter не
умеет мягко жить без коллектора, поэтому регистрация провайдера выполняется
только после успешной проверки; сетевые ошибки возвращаются как
недоступность, а не поднимаются наружу.
"""

from __future__ import annotations

import asyncio
import contextlib
import ssl
from dataclasses import dataclass
from time import perf_counter
from typing import Any
from urllib.parse import urlparse

import httpx

from src.agent_core.agent_tracing.ca import resolve_ca_certificate
from src.infrastructure.http.http_factory import create_async_http_factory
from src.infrastructure.logging import get_logger

_log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class CollectorHealth:
    """Результат проверки коллектора.

    Attributes:
        endpoint: Проверявшийся адрес.
        available: Доступен ли коллектор.
        latency_ms: Длительность проверки в миллисекундах.
        detail: Причина недоступности либо дополнительный контекст.
    """

    endpoint: str
    available: bool
    latency_ms: float = 0.0
    detail: str | None = None


async def check_collector(config: Any) -> CollectorHealth:
    """Проверить доступность коллектора.

    Для `http/protobuf` выполняется `GET <health_path>`; для gRPC проверяется,
    что фактический gRPC-endpoint принимает TCP-соединение.

    Args:
        config: Объект с полями endpoint/пути/протокол/CA (совместимый конфиг
            backend'а).

    Returns:
        Результат проверки; сетевые ошибки не поднимаются, а попадают в `detail`.
    """
    started = perf_counter()
    if config.protocol == 'grpc':
        available, detail = await _probe_tcp(config)
    else:
        available, detail = await _probe_http(config)

    elapsed = round((perf_counter() - started) * 1000, 2)
    endpoint = config.health_url if config.protocol != 'grpc' else config.traces_url
    _log.debug(
        'проверка коллектора завершена',
        extra={'endpoint': endpoint, 'available': available, 'latency_ms': elapsed},
    )
    return CollectorHealth(
        endpoint=endpoint,
        available=available,
        latency_ms=elapsed,
        detail=detail,
    )


async def _probe_http(config: Any) -> tuple[bool, str | None]:
    """Проверить коллектор HTTP-запросом к health-пути."""
    resolution = resolve_ca_certificate(config.ca_certificate)
    if resolution.error is not None:
        error_type = {'conflict': 'ValueError', 'unreadable': 'PermissionError'}.get(
            resolution.error, 'FileNotFoundError'
        )
        return False, f'{error_type}: {resolution.detail or resolution.error}'
    try:
        verify: bool | ssl.SSLContext = config.base_url.startswith('https://')
        if resolution.path is not None:
            verify = ssl.create_default_context(cafile=resolution.path)
    except (OSError, ssl.SSLError) as exc:
        return False, f'{type(exc).__name__}: {exc}'
    client = create_async_http_factory(
        base_url=config.base_url,
        timeout=config.probe_timeout,
        attempts=1,
        verify=verify,
    )
    try:
        async with client:
            response = await client.get(config.health_path)
            response.raise_for_status()
    except httpx.HTTPError as exc:
        return False, f'{type(exc).__name__}: {exc}'
    return True, None


async def _probe_tcp(config: Any) -> tuple[bool, str | None]:
    """Проверить, что фактический gRPC endpoint принимает соединения."""
    resolution = resolve_ca_certificate(config.ca_certificate)
    if resolution.error is not None:
        error_type = {'conflict': 'ValueError', 'unreadable': 'PermissionError'}.get(
            resolution.error, 'FileNotFoundError'
        )
        return False, f'{error_type}: {resolution.detail or resolution.error}'
    parsed = urlparse(config.traces_url)
    host = parsed.hostname or 'localhost'
    port = parsed.port or config.effective_grpc_port
    try:
        async with asyncio.timeout(config.probe_timeout):
            _, writer = await asyncio.open_connection(host, port)
    except (TimeoutError, OSError) as exc:
        return False, f'{type(exc).__name__}: {exc}'

    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    return True, None


__all__ = ['CollectorHealth', 'check_collector']
