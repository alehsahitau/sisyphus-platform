"""Проверка доступности коллектора Phoenix и опциональный локальный запуск.

Модуль отвечает на единственный вопрос: есть ли куда отправлять спаны. Это
критично, потому что OTLP-экспортёр не умеет «мягко» жить без коллектора:
`SimpleSpanProcessor` добавляет сетевой таймаут в каждый закрываемый спан, а
`BatchSpanProcessor` начинает писать ошибки экспорта по таймеру. Поэтому
регистрация провайдера выполняется только после успешной проверки.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import os
import ssl
from dataclasses import dataclass
from time import perf_counter
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import httpx

from src.agent_core.agent_tracing.ca import resolve_ca_certificate
from src.agent_core.agent_tracing.errors import TracingNotInstalledError
from src.infrastructure.http.http_factory import create_async_http_factory
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from typing import Any

    from src.agent_core.agent_tracing.settings import PhoenixTracingConfig

_log = get_logger(__name__)

#: Локально поднятая сессия Phoenix; хранится, чтобы не запускать её дважды.
_LOCAL_SESSION: Any = None


@dataclass(frozen=True, slots=True)
class CollectorHealth:
    """Результат проверки коллектора Phoenix.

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


async def check_collector(config: PhoenixTracingConfig) -> CollectorHealth:
    """Проверить доступность коллектора Phoenix.

    Для `http/protobuf` выполняется `GET /healthz`; для gRPC проверяется, что
    порт принимает TCP-соединение, так как health-путь там не обслуживается.

    Args:
        config: Конфиг трейсинга.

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
        'проверка коллектора Phoenix завершена',
        extra={'endpoint': endpoint, 'available': available, 'latency_ms': elapsed},
    )
    return CollectorHealth(
        endpoint=endpoint,
        available=available,
        latency_ms=elapsed,
        detail=detail,
    )


async def _probe_http(config: PhoenixTracingConfig) -> tuple[bool, str | None]:
    """Проверить коллектор HTTP-запросом к `/healthz`.

    Args:
        config: Конфиг трейсинга.

    Returns:
        Кортеж «доступен, причина недоступности».
    """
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
        # Недоступный/битый CA не должен ронять процесс при required=false.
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


async def _probe_tcp(config: PhoenixTracingConfig) -> tuple[bool, str | None]:
    """Проверить, что фактический gRPC endpoint коллектора принимает соединения.

    Args:
        config: Конфиг трейсинга.

    Returns:
        Кортеж «доступен, причина недоступности».
    """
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


async def launch_local_collector(config: PhoenixTracingConfig) -> CollectorHealth:
    """Поднять локальный in-process Phoenix и дождаться его готовности.

    Сессия живёт внутри процесса приложения: она удобна для локальной отладки, но
    хранит трейсы в памяти и умирает вместе с процессом. Для постоянного
    инстанса поднимайте отдельный сервис (pinned Phoenix v23.2.0; digest — в
    `compose.prod-like.yml`/`docs/arch/deployment.md`):

        docker run -p 6006:6006 -p 4317:4317 arizephoenix/phoenix@sha256:1da28a01ffc354d504210ba015c8feed2830691ba3b7d7142c55fd803e13aa21

    Args:
        config: Конфиг трейсинга.

    Returns:
        Результат проверки после запуска.

    Raises:
        TracingNotInstalledError: Если не установлен пакет `arize-phoenix`.
    """
    global _LOCAL_SESSION  # noqa: PLW0603 - сессия Phoenix одна на процесс

    if _LOCAL_SESSION is None:
        try:
            # Тяжёлый пакет: импортируем только при autostart и не держим
            # зависимостью приложения (экспорт делает arize-phoenix-otel).
            px: Any = importlib.import_module('phoenix')
        except ImportError as exc:
            raise TracingNotInstalledError('arize-phoenix', 'локального запуска коллектора') from exc

        # Параметр `port` в `launch_app` объявлен deprecated: порт задаётся через окружение.
        os.environ.setdefault(config.port_env_var, str(config.autostart_port))
        _LOCAL_SESSION = await asyncio.to_thread(px.launch_app)
        _log.info(
            'локальный Phoenix запущен',
            extra={'url': getattr(_LOCAL_SESSION, 'url', config.base_url), 'port': config.autostart_port},
        )

    return await _wait_until_ready(config)


async def _wait_until_ready(config: PhoenixTracingConfig, attempts: int | None = None) -> CollectorHealth:
    """Дождаться готовности коллектора после запуска.

    Args:
        config: Конфиг трейсинга.
        attempts: Число проверок с шагом `probe_timeout / 2`; при `None`
            берётся `config.readiness_attempts`.

    Returns:
        Последний результат проверки.
    """
    total = config.readiness_attempts if attempts is None else attempts
    health = await check_collector(config)
    for _ in range(total - 1):
        if health.available:
            return health
        await asyncio.sleep(config.probe_timeout / 2)
        health = await check_collector(config)
    return health


async def close_local_collector() -> None:
    """Остановить локально поднятую сессию Phoenix, если она была запущена.

    Вызывается при остановке трейсинга: иначе поток сервера Phoenix доживает до
    финализации интерпретатора и шумит трассировкой в stderr.
    """
    global _LOCAL_SESSION  # noqa: PLW0603 - сессия Phoenix одна на процесс

    if _LOCAL_SESSION is None:
        return

    _LOCAL_SESSION = None
    try:
        px: Any = importlib.import_module('phoenix')
    except ImportError:
        return

    with contextlib.suppress(Exception):
        await asyncio.to_thread(px.close_app)
    _log.info('локальный Phoenix остановлен')


def local_session_url() -> str | None:
    """Вернуть URL локально поднятой сессии Phoenix.

    Returns:
        Адрес UI либо `None`, если локальная сессия не запускалась.
    """
    if _LOCAL_SESSION is None:
        return None
    url = getattr(_LOCAL_SESSION, 'url', None)
    return url if isinstance(url, str) else None
