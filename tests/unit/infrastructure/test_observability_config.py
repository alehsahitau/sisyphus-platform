"""Нейтральная конфигурация наблюдаемости и совместимый Phoenix-конфиг."""

from __future__ import annotations

import json
import logging
import os
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import SecretStr, ValidationError

import src.infrastructure.observability as observability_package
from src.agent_core.agent_tracing import TracingPolicy
from src.agent_core.agent_tracing.ca import resolve_ca_certificate
from src.infrastructure.config.app_config import BaseAppConfig, Environment, clear_config_cache
from src.infrastructure.config.observability import (
    LangfuseSection,
    MLflowSection,
    ObservabilityConfig,
    OpikSection,
    PhoenixSection,
    PhoenixTracingConfig,
)
from src.infrastructure.observability import PhoenixBackend, resolve_observability_config

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated_observability_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Изолировать env, dotenv и кэш конфигов наблюдаемости."""
    for name in list(os.environ):
        if name.startswith(('OBSERVABILITY_', 'PHOENIX_', 'OTEL_EXPORTER_OTLP_', 'LANGFUSE_', 'MLFLOW_', 'OPIK_')):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('APP_ENV', 'local')
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    clear_config_cache()
    yield
    clear_config_cache()


def _cert_file(tmp_path: Path, name: str = 'ca.pem') -> str:
    """Создать читаемый файл-заглушку CA."""
    path = tmp_path / name
    path.write_text('-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n', encoding='utf-8')
    return str(path)


def test_phoenix_fallback_reads_legacy_env_without_vendor_variables(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без `OBSERVABILITY_*` fallback ядра и `PhoenixBackend(None)` читают legacy `PHOENIX_*`."""
    ca_path = _cert_file(tmp_path, 'legacy-ca.pem')
    monkeypatch.setenv('APP_ENV', 'test')
    monkeypatch.setenv('PHOENIX_COLLECTOR_ENDPOINT', 'https://phoenix.legacy.example:6006')
    monkeypatch.setenv('PHOENIX_PROJECT', 'legacy-project')
    monkeypatch.setenv('PHOENIX_CA_CERTIFICATE', ca_path)
    monkeypatch.setenv('LANGFUSE_HOST', 'https://vendor-langfuse.example')
    monkeypatch.setenv('LANGFUSE_SECRET_KEY', 'vendor-langfuse-secret')
    monkeypatch.setenv('MLFLOW_TRACKING_URI', 'https://vendor-mlflow.example')
    monkeypatch.setenv('OPIK_API_KEY', 'vendor-opik-key')
    monkeypatch.setenv('OPIK_PROJECT_NAME', 'vendor-opik-project')
    clear_config_cache()

    adapter = PhoenixBackend(None)
    default_backend = observability_package._resolve_default_backend(TracingPolicy())
    assert isinstance(default_backend, PhoenixBackend)

    for backend in (adapter, default_backend):
        assert backend.config.collector_endpoint == 'https://phoenix.legacy.example:6006'
        assert backend.config.project_name == 'legacy-project'
        assert backend.config.ca_certificate == ca_path
        descriptor = backend.describe_exporter(TracingPolicy(enabled=True, backend='phoenix'))
        assert descriptor.endpoint == 'https://phoenix.legacy.example:6006/v1/traces'
        assert descriptor.project_name == 'legacy-project'
        assert descriptor.certificate_path == ca_path


def test_neutral_observability_env_wins_over_legacy_phoenix_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При наличии `OBSERVABILITY_*` приоритет у нейтральной конфигурации."""
    legacy_ca = _cert_file(tmp_path, 'legacy-ca.pem')
    neutral_ca = _cert_file(tmp_path, 'neutral-ca.pem')
    monkeypatch.setenv('APP_ENV', 'test')
    monkeypatch.setenv('PHOENIX_COLLECTOR_ENDPOINT', 'https://phoenix.legacy.example:6006')
    monkeypatch.setenv('PHOENIX_PROJECT', 'legacy-project')
    monkeypatch.setenv('PHOENIX_CA_CERTIFICATE', legacy_ca)
    monkeypatch.setenv('OBSERVABILITY_PHOENIX__COLLECTOR_ENDPOINT', 'https://phoenix.neutral.example:6006')
    monkeypatch.setenv('OBSERVABILITY_PHOENIX__PROJECT_NAME', 'neutral-project')
    monkeypatch.setenv('OBSERVABILITY_PHOENIX__CA_CERTIFICATE', neutral_ca)
    clear_config_cache()

    resolved = resolve_observability_config()
    adapter = PhoenixBackend(None)
    default_backend = observability_package._resolve_default_backend(TracingPolicy())
    assert isinstance(default_backend, PhoenixBackend)

    assert resolved.backend == 'phoenix'
    assert resolved.phoenix.collector_endpoint == 'https://phoenix.neutral.example:6006'
    assert resolved.phoenix.project_name == 'neutral-project'
    assert resolved.phoenix.ca_certificate == neutral_ca
    for backend in (adapter, default_backend):
        assert backend.config.collector_endpoint == 'https://phoenix.neutral.example:6006'
        assert backend.config.project_name == 'neutral-project'
        assert backend.config.ca_certificate == neutral_ca


def test_observability_config_defaults_cover_sections_and_secrets() -> None:
    """Нейтральная конфигурация содержит общие поля и типизированные секции."""
    config = ObservabilityConfig()

    assert config.enabled is True
    assert config.backend == 'phoenix'
    assert config.capture_content is False
    assert config.mask_spans is True
    assert config.batch is True
    assert isinstance(config.phoenix, PhoenixSection)
    assert isinstance(config.langfuse, LangfuseSection)
    assert isinstance(config.mlflow, MLflowSection)
    assert isinstance(config.opik, OpikSection)
    assert config.langfuse.base_url == 'https://cloud.langfuse.com'
    assert config.mlflow.traces_url.endswith('/v1/traces')
    assert config.opik.traces_url.endswith('/api/v1/private/otel/v1/traces')

    with_secret = ObservabilityConfig(
        backend='langfuse',
        langfuse=LangfuseSection(base_url='https://lf.example/', secret_key=SecretStr('sk-lf-secret')),
    )
    assert isinstance(with_secret.langfuse.secret_key, SecretStr)
    dumped = json.dumps(with_secret.safe_dump(), ensure_ascii=False)
    assert 'sk-lf-secret' not in dumped
    assert with_secret.langfuse.base_url == 'https://lf.example'


@pytest.mark.parametrize(
    ('field', 'value', 'pattern'),
    [
        ('capture_content', True, 'capture_content=True запрещён в production'),
        ('mask_spans', False, 'mask_spans=False запрещён в production'),
        ('batch', False, 'batch=False запрещён в production'),
    ],
)
def test_production_rejects_privacy_and_sync_violations(
    field: str,
    value: Any,
    pattern: str,
) -> None:
    """Production не допускает запись контента, снятие маски и синхронный экспорт."""
    with pytest.raises(ValueError, match=pattern):
        ObservabilityConfig(app_env=Environment.PROD, **{field: value})


def test_backend_sections_forbid_privacy_overrides() -> None:
    """Backend-специфичные секции не могут переопределять capture/mask."""
    for section_cls in (LangfuseSection, MLflowSection, OpikSection):
        for field in ('capture_content', 'mask_spans'):
            with pytest.raises(ValidationError):
                section_cls.model_validate({field: True})


def test_new_backends_ignore_vendor_env_and_read_explicit_app_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Vendor-переменные не читаются; явные `OBSERVABILITY_*` поля работают."""
    monkeypatch.setenv('LANGFUSE_HOST', 'https://vendor-langfuse.example')
    monkeypatch.setenv('LANGFUSE_SECRET_KEY', 'vendor-secret')
    monkeypatch.setenv('MLFLOW_TRACKING_URI', 'http://vendor-mlflow.example')
    monkeypatch.setenv('OPIK_API_KEY', 'vendor-opik')
    monkeypatch.setenv('OPIK_PROJECT_NAME', 'vendor-project')

    default = ObservabilityConfig.load()
    assert default.backend == 'phoenix'
    assert default.langfuse.base_url == 'https://cloud.langfuse.com'
    assert default.langfuse.secret_key is None
    assert default.mlflow.base_url == 'http://localhost:5000'
    assert default.opik.api_key is None
    assert default.opik.project_name == ''

    monkeypatch.setenv('OBSERVABILITY_BACKEND', 'langfuse')
    monkeypatch.setenv('OBSERVABILITY_LANGFUSE__BASE_URL', 'https://lf.example/')
    monkeypatch.setenv('OBSERVABILITY_LANGFUSE__SECRET_KEY', 'sk-lf-app-secret')
    monkeypatch.setenv('OBSERVABILITY_LANGFUSE__PROJECT_ID', 'project-1')
    clear_config_cache()

    configured = ObservabilityConfig.load()
    assert configured.backend == 'langfuse'
    assert configured.langfuse.base_url == 'https://lf.example'
    assert configured.langfuse.effective_project_id == 'project-1'
    assert isinstance(configured.langfuse.secret_key, SecretStr)
    assert configured.langfuse.secret_key.get_secret_value() == 'sk-lf-app-secret'


def test_backend_section_env_override_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Попытка задать capture/mask в секции через env отвергается схемой."""
    monkeypatch.setenv('OBSERVABILITY_LANGFUSE__CAPTURE_CONTENT', 'true')

    with pytest.raises(ValidationError):
        ObservabilityConfig.load()


def test_production_requires_https_for_external_new_backend() -> None:
    """Внешний endpoint нового backend'а в production обязан быть HTTPS."""
    with pytest.raises(ValueError, match='https'):
        ObservabilityConfig(
            app_env=Environment.PROD,
            backend='langfuse',
            langfuse=LangfuseSection(base_url='http://langfuse.example'),
        )

    local = ObservabilityConfig(
        app_env=Environment.PROD,
        backend='langfuse',
        langfuse=LangfuseSection(base_url='http://localhost:3000'),
    )
    assert local.backend == 'langfuse'


def test_legacy_phoenix_config_preserves_project_alias_warning(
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


def test_legacy_phoenix_ca_priority_conflict_and_readability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CA-resolver сохраняет приоритет, конфликт и проверку читаемости."""
    first = _cert_file(tmp_path, 'first.pem')
    second = _cert_file(tmp_path, 'second.pem')

    priority = resolve_ca_certificate(
        env={
            'PHOENIX_CA_CERTIFICATE': first,
            'OTEL_EXPORTER_OTLP_CERTIFICATE': first,
        }
    )
    conflict = resolve_ca_certificate(
        env={
            'PHOENIX_CA_CERTIFICATE': first,
            'OTEL_EXPORTER_OTLP_CERTIFICATE': second,
        }
    )
    missing = resolve_ca_certificate(env={'PHOENIX_CA_CERTIFICATE': str(tmp_path / 'missing.pem')})
    monkeypatch.setattr('src.agent_core.agent_tracing.ca.os.access', lambda path, mode: False)
    unreadable = resolve_ca_certificate(env={'PHOENIX_CA_CERTIFICATE': first})

    assert priority.path == first
    assert priority.source == 'PHOENIX_CA_CERTIFICATE'
    assert conflict.error == 'conflict'
    assert missing.error == 'missing'
    assert unreadable.error == 'unreadable'
