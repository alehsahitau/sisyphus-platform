"""Настройки HTTP API v1: in-process лимит запросов на пользователя.

Файла `config/api.toml` нет намеренно: все значения — дефолты класса, а файл из
одних дефолтов «замораживает» их и валит проверку каталога конфигурации. Стенд
правит лимит через env (`SISYPHUS_API_RATE_LIMIT__REQUESTS` и т.п.).
"""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import Field

from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection

__all__ = ['DEFAULT_MAX_TRACKED_USERS', 'ApiRateLimitSection', 'ApiSettings']

#: Верхняя граница числа отслеживаемых пользователей лимитера `/api/v1`.
DEFAULT_MAX_TRACKED_USERS = 4096


class ApiRateLimitSection(ConfigSection):
    """Per-user лимит запросов `/api/v1` (in-process, как login-throttle).

    Attributes:
        enabled: Выключить лимит (полезно для локальных замеров).
        requests: Сколько запросов разрешено в окне одному пользователю.
        window_seconds: Длительность окна в секундах.
        max_tracked_users: Верхняя граница числа отслеживаемых пользователей.
    """

    enabled: bool = True
    requests: int = Field(default=1200, ge=1)
    window_seconds: float = Field(default=60.0, gt=0)
    max_tracked_users: int = Field(default=DEFAULT_MAX_TRACKED_USERS, ge=1)


class ApiSettings(BaseAppConfig):
    """Настройки HTTP API v1 (env-only, без TOML-файла)."""

    model_config = BaseAppConfig.build_config(env_prefix='SISYPHUS_API_')

    config_files: ClassVar[tuple[str, ...]] = ()
    schema_version: Literal[1] = 1
    rate_limit: ApiRateLimitSection = Field(default_factory=ApiRateLimitSection)

    def check_invariants(self) -> None:
        """Кросс-полевых правил нет: pydantic уже держит положительность лимита."""
