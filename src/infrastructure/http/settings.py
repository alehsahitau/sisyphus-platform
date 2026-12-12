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
from pydantic import Field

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
    """

    model_config = BaseAppConfig.build_config(env_prefix='HTTP_')

    config_files: ClassVar[tuple[str, ...]] = ()

    timeout: float = Field(default=10.0, gt=0)
    attempts: int = Field(default=3, ge=1)
    backoff_factor: float = Field(default=0.5, ge=0)
    jitter_factor: float = Field(default=0.2, ge=0)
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
