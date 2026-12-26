"""Конфигурация Pre-Injection Scanner (`INJECTION_SCANNER_*`, TOML-файла нет).

Детерминированный сканер работает всегда; второй контур с оценкой модели
выключен по умолчанию (`decision_model_enabled=false`) и не делает ни одного
вызова. Отдельного `config/injection_scanner.toml` нет намеренно: значения —
дефолты класса, стенд переопределяет их через `INJECTION_SCANNER_*`.
"""

from __future__ import annotations

from typing import ClassVar

from src.infrastructure.config.app_config import BaseAppConfig

__all__ = ['InjectionScannerConfig']


class InjectionScannerConfig(BaseAppConfig):
    """Параметры необязательного второго контура сканера недоверенного текста."""

    model_config = BaseAppConfig.build_config(env_prefix='INJECTION_SCANNER_')
    config_files: ClassVar[tuple[str, ...]] = ()

    decision_model_enabled: bool = False

    def check_invariants(self) -> None:
        """Проверить инварианты конфигурации; дополнительных ограничений у флага нет."""
