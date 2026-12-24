"""PHOENIX_PROJECT canonical и алиас PHOENIX_PROJECT_NAME, изоляция env-валидации."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from src.agent_core.agent_tracing.settings import PhoenixTracingConfig
from src.infrastructure.config.app_config import Environment, clear_config_cache

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _isolated_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Изолировать env и кэш конфига между тестами."""
    for name in ('PHOENIX_PROJECT', 'PHOENIX_PROJECT_NAME', 'PHOENIX_GRPC_PORT', 'APP_ENV'):
        monkeypatch.delenv(name, raising=False)
    clear_config_cache()
    yield
    clear_config_cache()


def test_canonical_project_variable_wins_and_warns_on_conflict(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`PHOENIX_PROJECT` сильнее алиаса и предупреждает о расхождении."""
    monkeypatch.setenv('PHOENIX_PROJECT', 'canonical-project')
    monkeypatch.setenv('PHOENIX_PROJECT_NAME', 'alias-project')

    with caplog.at_level(logging.WARNING, logger='src.agent_core.agent_tracing.settings'):
        config = PhoenixTracingConfig.load()

    assert config.project_name == 'canonical-project'
    assert any(
        record.__dict__.get('canonical') == 'PHOENIX_PROJECT' and record.__dict__.get('alias') == 'PHOENIX_PROJECT_NAME'
        for record in caplog.records
    )


def test_project_name_alias_still_works_without_canonical(monkeypatch: pytest.MonkeyPatch) -> None:
    """Исторический `PHOENIX_PROJECT_NAME` продолжает задавать проект."""
    monkeypatch.setenv('PHOENIX_PROJECT_NAME', 'legacy-project')

    config = PhoenixTracingConfig.load()

    assert config.project_name == 'legacy-project'


def test_from_env_mapping_is_isolated_from_local_debug_toml() -> None:
    """Изолированный preflight-env не получает debug-значения `tracing.local.toml`."""
    config = PhoenixTracingConfig.from_env_mapping(
        {'PHOENIX_ENABLED': 'true', 'PHOENIX_PROJECT': 'prod-project', 'PHOENIX_REQUIRED': 'true'},
        app_env=Environment.PROD,
    )

    assert config.project_name == 'prod-project'
    assert config.mask_spans is True
    assert config.capture_content is False
    assert config.required is True


def test_from_env_mapping_project_conflict_uses_canonical(caplog: pytest.LogCaptureFixture) -> None:
    """Та же семантика canonical/alias действует для снимка env."""
    with caplog.at_level(logging.WARNING, logger='src.agent_core.agent_tracing.settings'):
        config = PhoenixTracingConfig.from_env_mapping(
            {'PHOENIX_PROJECT': 'canonical', 'PHOENIX_PROJECT_NAME': 'alias'},
            app_env=Environment.PROD,
        )

    assert config.project_name == 'canonical'
    assert any(record.levelno >= logging.WARNING for record in caplog.records)


def test_grpc_port_env_override_reaches_effective_grpc_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """`PHOENIX_GRPC_PORT` переопределяет `default_grpc_port` в эффективном endpoint."""
    monkeypatch.setenv('PHOENIX_GRPC_PORT', '15432')

    config = PhoenixTracingConfig(
        collector_endpoint='https://collector.local:8443',
        protocol='grpc',
        default_grpc_port=14317,
    )

    assert config.grpc_port == 15432
    assert config.effective_grpc_port == 15432
    assert config.traces_url == 'https://collector.local:15432'
