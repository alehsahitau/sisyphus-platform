"""SpendLimitsConfig и заглушка оценки: лимиты не enforce и не блокируют."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from src.application.shared.spend_limits import SpendLimitDecision, evaluate_spend_limit
from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.config.spend_limits import SpendLimitsConfig

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Изолировать env, dotenv и кэш экземпляров конфига."""
    for name in list(os.environ):
        if name.startswith('SPEND_LIMITS_'):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('APP_CONFIG_DIR', str(tmp_path))
    monkeypatch.delenv('APP_ENV', raising=False)
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    clear_config_cache()
    yield
    clear_config_cache()


def test_defaults_disable_enforcement_and_have_no_toml() -> None:
    """Лимиты выключены по умолчанию, отдельного TOML-файла нет."""
    config = SpendLimitsConfig.load()

    assert SpendLimitsConfig.config_files == ()
    assert config.enforcement_enabled is False
    assert config.max_cost_per_user_per_day_usd is None
    assert config.max_cost_per_run_usd is None
    assert config.currency == 'USD'
    assert config.source == 'provider_api'


def test_enforcement_enabled_is_rejected() -> None:
    """Включение enforcement отвергается, пока он не реализован."""
    with pytest.raises(ValueError, match='enforcement spend-лимитов не реализован'):
        SpendLimitsConfig(enforcement_enabled=True)


@pytest.mark.parametrize('field', ['max_cost_per_user_per_day_usd', 'max_cost_per_run_usd'])
def test_non_positive_limits_are_rejected(field: str) -> None:
    """Заданный лимит обязан быть строго положительным."""
    with pytest.raises(ValidationError):
        SpendLimitsConfig.model_validate({field: 0})
    with pytest.raises(ValidationError):
        SpendLimitsConfig.model_validate({field: -0.01})


def test_env_reads_limits() -> None:
    """Суммы читаются из env с префиксом `SPEND_LIMITS_`."""
    config = SpendLimitsConfig.from_env_mapping(
        {
            'SPEND_LIMITS_MAX_COST_PER_USER_PER_DAY_USD': '2.5',
            'SPEND_LIMITS_MAX_COST_PER_RUN_USD': '0.75',
        }
    )

    assert config.max_cost_per_user_per_day_usd == 2.5
    assert config.max_cost_per_run_usd == 0.75


def test_configured_limits_do_not_block_without_enforcement() -> None:
    """Заданные суммы не блокируют вызов, пока enforcement не реализован."""
    config = SpendLimitsConfig(
        max_cost_per_user_per_day_usd=1.0,
        max_cost_per_run_usd=0.5,
    )

    decision = evaluate_spend_limit(
        current_cost_per_user_per_day_usd=10.0,
        current_cost_per_run_usd=5.0,
        max_cost_per_user_per_day_usd=config.max_cost_per_user_per_day_usd,
        max_cost_per_run_usd=config.max_cost_per_run_usd,
    )

    assert decision == SpendLimitDecision(enforced=False, allowed=True, reason='not_implemented')
    assert decision.allowed is True
