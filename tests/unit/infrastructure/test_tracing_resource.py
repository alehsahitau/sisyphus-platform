"""Метки окружения в спанах Phoenix: профиль, сервис, версия сборки."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from src.agent_core.agent_tracing.settings import PhoenixTracingConfig
from src.agent_core.agent_tracing.tracing import _register_provider
from src.infrastructure.config.app_config import clear_config_cache
from src.infrastructure.config.runtime_env import RuntimeEnvConfig

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _isolated_runtime_config(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Версия сборки читается из RuntimeEnvConfig без кэша и личного env-файла."""
    monkeypatch.setattr(RuntimeEnvConfig, 'env_files', ())
    clear_config_cache()
    yield
    clear_config_cache()


class _FakeProvider:
    """Минимальная замена tracer provider с одним процессором для masking-обёртки."""

    def __init__(self) -> None:
        from types import SimpleNamespace  # noqa: PLC0415 - тестовый двойник внутреннего атрибута OTel

        from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: PLC0415 - реальный процессор нужен attach-обёртке
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: PLC0415 - тестовый экспортёр
            InMemorySpanExporter,
        )

        self._active_span_processor = SimpleNamespace(_span_processors=(SimpleSpanProcessor(InMemorySpanExporter()),))


def test_register_provider_sets_stand_resource_attributes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ресурс спанов различает окружение, процесс и версию сборки."""
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: PLC0415 - тестовый экспортёр

    # Arrange
    monkeypatch.setattr(
        'src.infrastructure.observability.phoenix_backend.build_otlp_exporter',
        lambda descriptor, session=None: InMemorySpanExporter(),
    )
    monkeypatch.setenv('APP_ENV', 'prod')
    monkeypatch.setenv('SISYPHUS_VERSION', '2026.11.15')
    config = PhoenixTracingConfig(
        collector_endpoint='https://phoenix.example',
        service_name='sisyphus-worker',
        mask_spans=True,
        required=True,
    )

    # Act
    provider = _register_provider(config)
    try:
        attributes = provider.resource.attributes
    finally:
        provider.shutdown()

    # Assert
    assert attributes['deployment.environment'] == 'prod'
    assert attributes['service.name'] == 'sisyphus-worker'
    assert attributes['service.version'] == '2026.11.15'


def test_register_provider_uses_default_version_and_no_pii(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без build-arg версия — `dev`, а в ресурс не попадают данные пользователя."""
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: PLC0415 - тестовый экспортёр

    # Arrange
    monkeypatch.setattr(
        'src.infrastructure.observability.phoenix_backend.build_otlp_exporter',
        lambda descriptor, session=None: InMemorySpanExporter(),
    )
    monkeypatch.delenv('SISYPHUS_VERSION', raising=False)
    monkeypatch.setenv('APP_ENV', 'local')

    # Act
    provider = _register_provider(PhoenixTracingConfig(mask_spans=False))
    try:
        attributes = provider.resource.attributes
    finally:
        provider.shutdown()

    # Assert
    assert attributes['service.version'] == 'dev'
    assert attributes['deployment.environment'] == 'local'
    assert {'user_id', 'run_id', 'email'}.isdisjoint(attributes)
