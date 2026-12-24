"""Настройки HTTP-слоя.

Клиент конфигурации HTTP-слоя на базе `BaseAppConfig`: таймауты,
ретраи, джиттер, набор ретраебельных статусов и пул соединений httpx.

В коде осознанно остаётся только `RETRY_EXCEPTIONS` — это типы python, а не
значения: набор расширяется импортом сторонних исключений
(например, `openai.RateLimitError`), что в toml не выражается.

Example:
    ```python
    from src.infrastructure.http.settings import HttpConfig

    config = HttpConfig.load()
    config.httpx_limits()  # httpx.Limits по секции [limits]
    ```
"""

from __future__ import annotations

import socket
from http import HTTPStatus
from typing import TYPE_CHECKING, ClassVar

import httpx
from httpx import ConnectError, Limits, TimeoutException
from pydantic import Field, field_validator

from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection

if TYPE_CHECKING:
    from collections.abc import Iterable
    from typing import Final

# Исключения, при которых выполняется повтор запроса.
# `Exception` в аннотации — чтобы можно было добавлять исключения сторонних
# библиотек (например, openai.RateLimitError).
RETRY_EXCEPTIONS: Final[Iterable[type[Exception]]] = (
    TimeoutException,
    ConnectError,
    httpx.NetworkError,
    socket.gaierror,  # DNS ошибки (например, "nodename nor servname provided, or not known")
    OSError,  # Ошибки уровня ОС (потенциально включая DNS resolution failures)
)

START_CODE: int = 400
LAST_CODE: int = 599

#: Дефолты HTTP-политики: единый источник для `HttpConfig` и клиентов без env.
DEFAULT_TIMEOUT_SEC: float = 10.0
DEFAULT_ATTEMPTS: int = 3
DEFAULT_BACKOFF_FACTOR: float = 0.5
DEFAULT_JITTER_FACTOR: float = 0.2

#: Максимум байт публичного документа, который читает `HttpPublicWeb`.
PUBLIC_WEB_MAX_BYTES: int = 2_000_000

#: Допустимые MIME-типы публичных документов.
PUBLIC_WEB_MIME_TYPES: frozenset[str] = frozenset(
    {
        'text/html',
        'text/plain',
        'text/markdown',
        'application/json',
        'application/xml',
        'text/xml',
    }
)

#: User-Agent публичного чтения страниц.
PUBLIC_WEB_USER_AGENT: str = 'SisyphusPlatform/1.0 (+https://github.com/alehsahitau/sisyphus-platform)'


class HttpLimitsSection(ConfigSection):
    """Ограничения пула соединений httpx.

    Attributes:
        max_connections: Верхняя граница общего числа соединений (`None` — дефолт httpx).
        max_keepalive_connections: Верхняя граница неактивных keep-alive соединений.
        keepalive_expiry: Время жизни неактивного keep-alive соединения (секунды).
    """

    max_connections: int | None = Field(default=100, gt=0)
    max_keepalive_connections: int | None = Field(default=20, gt=0)
    keepalive_expiry: float = Field(default=30.0, gt=0)


class BrowserSection(ConfigSection):
    """Браузерный рендер недоверенных страниц.

    Attributes:
        render_js: Включать Chromium, когда HTTP-ответ похож на пустой каркас.
        min_text_chars: Порог, ниже которого страница считается клиентской.
        timeout_sec: Таймаут навигации.
        settle_ms: Ожидание догрузки данных после `domcontentloaded`.
    """

    render_js: bool = True
    min_text_chars: int = Field(default=600, ge=0)
    timeout_sec: float = Field(default=20.0, gt=0)
    settle_ms: int = Field(default=800, ge=0, le=10_000)


class HttpConfig(BaseAppConfig):
    """Конфиг HTTP-слоя.

    Attributes:
        timeout: Таймаут запроса по умолчанию (секунды).
        attempts: Общее число попыток, включая первую.
        backoff_factor: Фактор экспоненциальной задержки: 0.5 -> 0.5s, 1s, 2s, ...
        jitter_factor: Доля случайного джиттера поверх backoff.
        verify_ssl: Проверка SSL-сертификатов.
        retry_statuses: HTTP-статусы, при которых запрос повторяется.
        limits: Ограничения пула соединений.
        max_response_bytes: Предел тела публичного документа.
        allowed_mime_types: Разрешённые MIME публичных документов.
        user_agent: User-Agent исходящих запросов публичного чтения.
    """

    model_config = BaseAppConfig.build_config(env_prefix='HTTP_')

    config_files: ClassVar[tuple[str, ...]] = ()

    timeout: float = Field(default=DEFAULT_TIMEOUT_SEC, gt=0)
    attempts: int = Field(default=DEFAULT_ATTEMPTS, ge=1)
    backoff_factor: float = Field(default=DEFAULT_BACKOFF_FACTOR, ge=0)
    jitter_factor: float = Field(default=DEFAULT_JITTER_FACTOR, ge=0, le=1)
    verify_ssl: bool = True
    retry_statuses: frozenset[int] = frozenset(
        {
            HTTPStatus.TOO_MANY_REQUESTS,  # 429
            HTTPStatus.BAD_GATEWAY,  # 502
            HTTPStatus.SERVICE_UNAVAILABLE,  # 503
            HTTPStatus.GATEWAY_TIMEOUT,  # 504
        }
    )
    limits: HttpLimitsSection = HttpLimitsSection()
    browser: BrowserSection = BrowserSection()
    max_response_bytes: int = Field(default=PUBLIC_WEB_MAX_BYTES, ge=1024)
    allowed_mime_types: frozenset[str] = PUBLIC_WEB_MIME_TYPES
    user_agent: str = Field(default=PUBLIC_WEB_USER_AGENT, min_length=1, max_length=200)

    @field_validator('allowed_mime_types')
    @classmethod
    def _normalize_mime_types(cls, value: frozenset[str]) -> frozenset[str]:
        """Привести MIME к нижнему регистру и запретить пустой allowlist."""
        normalized = frozenset(item.strip().lower() for item in value if item.strip())
        if not normalized:
            raise ValueError('allowed_mime_types не может быть пустым')
        return normalized

    def httpx_limits(self) -> Limits:
        """Собрать `httpx.Limits` по секции `[limits]`.

        Returns:
            Ограничения пула соединений.
        """
        return Limits(
            max_connections=self.limits.max_connections,
            max_keepalive_connections=self.limits.max_keepalive_connections,
            keepalive_expiry=self.limits.keepalive_expiry,
        )

    def check_invariants(self) -> None:
        """Проверить согласованность конфига HTTP-слоя.

        Raises:
            ValueError: Если пул соединений противоречив, набор ретраебельных
                статусов некорректен либо в production отключена проверка SSL.
        """
        pool = self.limits
        if (
            pool.max_connections is not None
            and pool.max_keepalive_connections is not None
            and pool.max_keepalive_connections > pool.max_connections
        ):
            raise ValueError(
                f'max_keepalive_connections={pool.max_keepalive_connections} '
                f'не может превышать max_connections={pool.max_connections}'
            )

        invalid = {status for status in self.retry_statuses if not START_CODE <= status <= LAST_CODE}
        if invalid:
            raise ValueError(f'retry_statuses допускает только 4xx/5xx, получено {sorted(invalid)}')

        if not self.is_production:
            return

        if not self.verify_ssl:
            raise ValueError('verify_ssl=False запрещён в production: трафик к внешним API должен проверяться')
