"""Каркас конфигурации spend-лимитов (`SPEND_LIMITS_`).

Enforcement собственных лимитов стоимости не реализован: `enforcement_enabled`
остаётся `false`, а попытка включить его отклоняется инвариантом, чтобы
конфигурация не создавала ложного ощущения защиты. Файла
`config/spend_limits.toml` нет намеренно: все значения — дефолты класса, а
файл из одних дефолтов замораживает их и валит проверку каталога конфигов.
"""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import Field

from src.infrastructure.config.app_config import BaseAppConfig


class SpendLimitsConfig(BaseAppConfig):
    """Каркас лимитов стоимости без enforcement."""

    model_config = BaseAppConfig.build_config(env_prefix='SPEND_LIMITS_')
    config_files: ClassVar[tuple[str, ...]] = ()

    enforcement_enabled: bool = False
    max_cost_per_user_per_day_usd: float | None = Field(default=None, gt=0)
    max_cost_per_run_usd: float | None = Field(default=None, gt=0)
    currency: Literal['USD'] = 'USD'
    source: Literal['provider_api'] = 'provider_api'

    def check_invariants(self) -> None:
        """Отклонить включение enforcement, пока он не реализован.

        Raises:
            ValueError: `enforcement_enabled=true` — лимиты остаются
                декларацией и не блокируют вызовы.
        """
        if self.enforcement_enabled:
            raise ValueError('enforcement_enabled=true не поддержан: enforcement spend-лимитов не реализован')


__all__ = ['SpendLimitsConfig']
