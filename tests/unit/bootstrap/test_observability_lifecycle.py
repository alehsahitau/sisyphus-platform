"""Bootstrap lifecycle наблюдаемости: neutral selection, legacy-фолбэк и деградация."""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

import src.bootstrap as bootstrap_package
from src.agent_core.agent_tracing import CollectorUnavailableError, TracingPolicy
from src.bootstrap import observability as bootstrap_observability
from src.bootstrap.observability import setup_observability, shutdown_observability
from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.config.observability import (
    LangfuseSection,
    ObservabilityConfig,
    PhoenixSection,
)
from src.infrastructure.observability import LangfuseBackend, PhoenixBackend

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _isolated_observability_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Изолировать env, dotenv и кэш конфигов наблюдаемости."""
    for name in list(os.environ):
        if name.startswith(('OBSERVABILITY_', 'PHOENIX_', 'OTEL_EXPORTER_OTLP_')):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('APP_ENV', 'local')
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    clear_config_cache()
    yield
    clear_config_cache()


class _CaptureSetup:
    """Фейковый core setup, записывающий политику и backend без OTel."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(
        self,
        config: Any,
        *,
        force: bool = False,
        backend: Any = None,
    ) -> SimpleNamespace:
        self.calls.append({'config': config, 'force': force, 'backend': backend})
        return SimpleNamespace(enabled=False, backend_id=getattr(backend, 'id', ''))


async def test_neutral_config_selects_langfuse_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Явный `OBSERVABILITY_BACKEND=langfuse` выбирает Langfuse backend и политику."""
    monkeypatch.setenv('OBSERVABILITY_BACKEND', 'langfuse')
    monkeypatch.setenv('OBSERVABILITY_LANGFUSE__BASE_URL', 'https://langfuse.example.test')
    monkeypatch.setenv('OBSERVABILITY_LANGFUSE__PROJECT_ID', 'project-1')
    monkeypatch.setenv('OBSERVABILITY_LANGFUSE__SECRET_KEY', 'sk-lf-secret')
    clear_config_cache()
    capture = _CaptureSetup()
    monkeypatch.setattr(bootstrap_observability, '_core_setup_tracing', capture)

    result = await setup_observability()

    assert result.backend_id == 'langfuse'
    assert len(capture.calls) == 1
    call = capture.calls[0]
    policy = call['config']
    assert isinstance(policy, TracingPolicy)
    assert policy.enabled is True
    assert policy.backend == 'langfuse'
    assert isinstance(call['backend'], LangfuseBackend)
    assert call['backend']._base_url == 'https://langfuse.example.test'


async def test_legacy_phoenix_env_is_translated_to_neutral_phoenix(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без `OBSERVABILITY_*` старые `PHOENIX_*` дают Phoenix-секцию и адаптер."""
    monkeypatch.setenv('APP_ENV', 'test')
    monkeypatch.setenv('PHOENIX_COLLECTOR_ENDPOINT', 'https://phoenix.example.test:6006')
    monkeypatch.setenv('PHOENIX_PROJECT_NAME', 'legacy-project')
    monkeypatch.setenv('PHOENIX_FEEDBACK_ANNOTATIONS_ENABLED', 'true')
    clear_config_cache()
    capture = _CaptureSetup()
    monkeypatch.setattr(bootstrap_observability, '_core_setup_tracing', capture)

    result = await setup_observability()

    assert result.backend_id == 'phoenix'
    call = capture.calls[0]
    policy = call['config']
    assert isinstance(policy, TracingPolicy)
    assert policy.backend == 'phoenix'
    assert policy.project_name == 'legacy-project'
    assert policy.endpoint == 'https://phoenix.example.test:6006/v1/traces'
    backend = call['backend']
    assert isinstance(backend, PhoenixBackend)
    assert backend.config.feedback_annotations_enabled is True


async def test_explicit_neutral_config_overrides_legacy_phoenix_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Явный `OBSERVABILITY_*` сильнее legacy: Phoenix не включается молча."""
    monkeypatch.setenv('OBSERVABILITY_ENABLED', 'false')
    monkeypatch.setenv('OBSERVABILITY_BACKEND', 'langfuse')
    monkeypatch.setenv('PHOENIX_ENABLED', 'true')
    monkeypatch.setenv('PHOENIX_COLLECTOR_ENDPOINT', 'https://phoenix.example.test:6006')
    clear_config_cache()
    capture = _CaptureSetup()
    monkeypatch.setattr(bootstrap_observability, '_core_setup_tracing', capture)

    result = await setup_observability()

    assert result.backend_id == 'langfuse'
    call = capture.calls[0]
    assert call['config'].enabled is False
    assert call['config'].backend == 'langfuse'
    assert isinstance(call['backend'], LangfuseBackend)


async def test_invalid_neutral_config_does_not_fall_back_to_phoenix(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ошибка в `OBSERVABILITY_BACKEND` поднимается, а не откатывается к Phoenix."""
    monkeypatch.setenv('OBSERVABILITY_BACKEND', 'unknown-backend')
    monkeypatch.setenv('PHOENIX_ENABLED', 'true')
    clear_config_cache()
    capture = _CaptureSetup()
    monkeypatch.setattr(bootstrap_observability, '_core_setup_tracing', capture)

    with pytest.raises(ValueError, match='backend'):
        await setup_observability()
    assert capture.calls == []


async def test_disabled_neutral_config_returns_disabled_handle_without_probe() -> None:
    """`OBSERVABILITY_ENABLED=false` выключает слой до probe и не поднимает провайдер."""
    config = ObservabilityConfig(
        backend='langfuse',
        enabled=False,
        langfuse=LangfuseSection(base_url='https://langfuse.example.test'),
    )
    await shutdown_observability()
    try:
        handle = await setup_observability(config)
    finally:
        await shutdown_observability()

    assert handle.enabled is False
    assert handle.backend_id == 'langfuse'


async def test_required_and_optional_collector_use_typed_error() -> None:
    """`required=True` даёт типизированную ошибку, `required=False` — выключенный handle."""
    base = ObservabilityConfig(
        app_env='local',
        backend='phoenix',
        enabled=True,
        probe=True,
        probe_timeout=0.05,
        phoenix=PhoenixSection(collector_endpoint='http://127.0.0.1:59996'),
    )
    await shutdown_observability()

    with pytest.raises(CollectorUnavailableError):
        await setup_observability(base.model_copy(update={'required': True}), force=True)
    await shutdown_observability()

    handle = await setup_observability(base, force=True)
    try:
        assert handle.enabled is False
        assert handle.reason
    finally:
        await shutdown_observability()


async def test_compat_setup_tracing_routes_through_neutral_lifecycle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Совместимое имя `src.bootstrap.setup_tracing` идёт через neutral wrapper."""
    seen: list[object] = []

    async def _fake_setup(config: Any | None = None, *, force: bool = False) -> SimpleNamespace:
        seen.append((config, force))
        return SimpleNamespace(enabled=False)

    async def _fake_shutdown() -> None:
        seen.append('shutdown')

    monkeypatch.setattr(bootstrap_observability, 'setup_observability', _fake_setup)
    monkeypatch.setattr(bootstrap_observability, 'shutdown_observability', _fake_shutdown)
    config = ObservabilityConfig(enabled=False)

    await bootstrap_package.setup_tracing(config, force=True)
    await bootstrap_package.shutdown_tracing()

    assert seen == [(config, True), 'shutdown']
