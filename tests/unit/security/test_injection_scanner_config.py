"""Конфигурация сканера: `decision_model_enabled=false` по умолчанию и env-переопределение."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.config.injection_scanner import InjectionScannerConfig

if TYPE_CHECKING:
    import pytest


def test_injection_scanner_config_defaults_to_disabled_decision_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """По умолчанию второй контур выключен, TOML-файла нет."""
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    monkeypatch.setenv('INJECTION_SCANNER_DECISION_MODEL_ENABLED', 'false')
    clear_config_cache()

    config = InjectionScannerConfig.load()

    assert config.decision_model_enabled is False
    assert InjectionScannerConfig.config_files == ()
    clear_config_cache()


def test_injection_scanner_config_reads_env_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Флаг второго контура задаётся окружением `INJECTION_SCANNER_*`."""
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    monkeypatch.setenv('INJECTION_SCANNER_DECISION_MODEL_ENABLED', 'true')
    clear_config_cache()

    config = InjectionScannerConfig.load()

    assert config.decision_model_enabled is True
    clear_config_cache()
