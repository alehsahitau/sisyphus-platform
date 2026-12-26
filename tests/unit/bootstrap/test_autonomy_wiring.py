"""Проводка AdaptiveAutonomy и сводки расходов в composition root."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from src.application.autonomy.dto import SetAutonomyModeCommand
from src.application.autonomy.hitl import AutonomyHitlService
from src.domain.autonomy import AutonomyMode
from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.decision_models.autonomy import AdaptiveAutonomyGate
from tests.support.container import build_test_container

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Изолировать env, dotenv стенда и кэш конфигов decision models/spend."""
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    monkeypatch.setattr(BaseAppConfig, 'use_profile_env_files', False)
    for name in list(os.environ):
        if name.startswith(('DECISION_MODELS_', 'SPEND_LIMITS_')):
            monkeypatch.delenv(name, raising=False)
    clear_config_cache()
    yield
    clear_config_cache()


def _enable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_AUTONOMY_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BASE_URL', 'http://127.0.0.1:8080')


async def test_autonomy_is_disabled_by_default_but_services_are_wired() -> None:
    """По умолчанию фича выключена, настройки и сводка расходов доступны и честны."""
    container = build_test_container()

    assert isinstance(container.autonomy_hitl_service, AutonomyHitlService)
    assert container.autonomy_hitl_service._gate is None
    view = await container.get_autonomy_settings_query.execute(user_id='usr-1')
    assert view.mode is AutonomyMode.MANUAL
    assert view.feature_enabled is False
    saved = await container.set_autonomy_mode_use_case.execute(SetAutonomyModeCommand(user_id='usr-1', mode='high'))
    assert saved.mode is AutonomyMode.HIGH
    assert saved.feature_enabled is False
    summary = await container.get_user_spend_summary_query.execute(user_id='usr-1')
    assert summary.currency == 'USD'
    assert summary.today_cost_usd == 0.0
    assert summary.month_runs == 0
    assert summary.limits_enforced is False


async def test_autonomy_flags_build_gate_and_report_feature_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Мастер-флаг и подфлаг собирают гейт поверх runtime и включают feature_enabled."""
    _enable(monkeypatch)
    container = build_test_container()

    service = container.autonomy_hitl_service
    assert service is not None
    assert isinstance(service._gate, AdaptiveAutonomyGate)
    assert container.decision_models_runtime is not None
    view = await container.get_autonomy_settings_query.execute(user_id='usr-1')
    assert view.feature_enabled is True


async def test_master_flag_without_autonomy_subflag_keeps_feature_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Одного мастер-флага без `autonomy_enabled` недостаточно."""
    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BASE_URL', 'http://127.0.0.1:8080')
    container = build_test_container()

    assert container.autonomy_hitl_service is not None
    assert container.autonomy_hitl_service._gate is None
    view = await container.get_autonomy_settings_query.execute(user_id='usr-1')
    assert view.feature_enabled is False


async def test_broken_decision_models_config_does_not_crash_startup(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка конфигурации классификатора оставляет автономию выключенной без падения."""
    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_AUTONOMY_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BACKEND', 'openai')
    container = build_test_container()

    assert container.autonomy_hitl_service is not None
    assert container.autonomy_hitl_service._gate is None
    view = await container.get_autonomy_settings_query.execute(user_id='usr-1')
    assert view.feature_enabled is False
    misconfigured = [
        record for record in caplog.records if record.__dict__.get('code') == 'decision_models_disabled_misconfigured'
    ]
    assert misconfigured


async def test_spend_limits_are_declared_not_enforced_in_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """SpendLimitsConfig передаёт декларацию в сводку, enforcement остаётся выключенным."""
    monkeypatch.setenv('SPEND_LIMITS_MAX_COST_PER_USER_PER_DAY_USD', '1.5')
    monkeypatch.setenv('SPEND_LIMITS_MAX_COST_PER_RUN_USD', '0.25')
    container = build_test_container()

    summary = await container.get_user_spend_summary_query.execute(user_id='usr-1')

    assert summary.limits_enforced is False
    assert summary.declared_limits.max_cost_per_user_per_day_usd == 1.5
    assert summary.declared_limits.max_cost_per_run_usd == 0.25
