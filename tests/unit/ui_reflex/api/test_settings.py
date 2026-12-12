# mypy: disable-error-code="no-untyped-def,arg-type"
"""Настройки HTTP API v1 (`ApiSettings`): env-only лимит без файла."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.infrastructure.config.api import ApiRateLimitSection, ApiSettings
from src.infrastructure.config.app_config import clear_config_cache


def test_rate_limit_defaults() -> None:
    """Стартовый лимит — 1200 запросов за 60 секунд."""
    clear_config_cache()
    settings = ApiSettings.load()

    assert settings.rate_limit.enabled is True
    assert settings.rate_limit.requests == 1200
    assert settings.rate_limit.window_seconds == 60.0
    assert settings.config_files == ()


def test_rate_limit_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """Env переопределяет лимит без файла конфигурации."""
    monkeypatch.setenv('SISYPHUS_API_RATE_LIMIT__REQUESTS', '42')
    monkeypatch.setenv('SISYPHUS_API_RATE_LIMIT__WINDOW_SECONDS', '30')
    clear_config_cache()

    settings = ApiSettings.reload()

    assert settings.rate_limit.requests == 42
    assert settings.rate_limit.window_seconds == 30.0


@pytest.mark.parametrize('requests', [0, -1])
def test_rate_limit_invariants_reject_zero(requests: int) -> None:
    """Нулевой/отрицательный лимит не проходит валидацию."""
    with pytest.raises(ValidationError):
        ApiRateLimitSection(requests=requests)
