"""Эффективные OTLP endpoint'ы, gRPC-порт, CA-resolver и preflight."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from scripts.ops.production_preflight import evaluate_env

from src.agent_core.agent_tracing import PhoenixTracingConfig, collector as collector_module, tracing as tracing_module
from src.agent_core.agent_tracing.ca import (
    CaCertificateResolution,
    resolve_ca_certificate,
)
from src.agent_core.agent_tracing.collector import check_collector
from src.agent_core.agent_tracing.errors import TracingError
from src.agent_core.agent_tracing.tracing import _register_provider
from src.infrastructure.observability.phoenix_annotations import PhoenixFeedbackAnnotator

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path


@pytest.fixture(autouse=True)
def _clean_phoenix_ca_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Изолировать CA-переменные процесса и кэш конфигурации."""
    for name in ('PHOENIX_CA_CERTIFICATE', 'OTEL_EXPORTER_OTLP_CERTIFICATE', 'PHOENIX_GRPC_PORT'):
        monkeypatch.delenv(name, raising=False)


def _cert_file(tmp_path: Path, name: str = 'ca.pem') -> str:
    """Создать читаемый файл-заглушку CA (resolver проверяет только доступность)."""
    path = tmp_path / name
    path.write_text('-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n', encoding='utf-8')
    return str(path)


def test_http_endpoint_keeps_custom_port_and_feedback_uses_rest_base() -> None:
    """HTTP OTLP использует пользовательский порт, а feedback — тот же REST base."""
    config = PhoenixTracingConfig(
        collector_endpoint='https://phoenix.example.test:8443',
        protocol='http/protobuf',
    )

    assert config.base_url == 'https://phoenix.example.test:8443'
    assert config.traces_url == 'https://phoenix.example.test:8443/v1/traces'
    assert config.health_url == 'https://phoenix.example.test:8443/healthz'
    annotator = PhoenixFeedbackAnnotator(config=config)
    assert annotator._endpoint == 'https://phoenix.example.test:8443/v1/trace_annotations'


def test_grpc_endpoint_uses_grpc_port_and_base_url_stays_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    """gRPC-экспорт не забирает HTTP-порт :6006; PHOENIX_GRPC_PORT и default_grpc_port участвуют."""
    config = PhoenixTracingConfig(
        collector_endpoint='http://collector.local:6006',
        protocol='grpc',
    )
    assert config.base_url == 'http://collector.local:6006'
    assert config.traces_url == 'http://collector.local:4317'
    assert PhoenixFeedbackAnnotator(config=config)._endpoint == 'http://collector.local:6006/v1/trace_annotations'

    custom = PhoenixTracingConfig(
        collector_endpoint='https://collector.local:8443',
        protocol='grpc',
        default_grpc_port=14317,
    )
    assert custom.traces_url == 'https://collector.local:14317'

    monkeypatch.setenv('PHOENIX_GRPC_PORT', '15432')
    from_env = PhoenixTracingConfig(
        collector_endpoint='https://collector.local:8443',
        protocol='grpc',
        default_grpc_port=14317,
    )
    assert from_env.traces_url == 'https://collector.local:15432'


async def test_grpc_probe_checks_effective_export_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """Probe gRPC проверяет фактический gRPC-порт, а не HTTP-endpoint :6006."""
    seen: dict[str, Any] = {}

    class _Writer:
        def close(self) -> None:
            seen['closed'] = True

        async def wait_closed(self) -> None:
            return None

    async def _open_connection(host: str, port: int) -> tuple[Any, _Writer]:
        seen['host'] = host
        seen['port'] = port
        return object(), _Writer()

    monkeypatch.setattr(collector_module.asyncio, 'open_connection', _open_connection)
    config = PhoenixTracingConfig(
        collector_endpoint='http://collector.local:6006',
        protocol='grpc',
        default_grpc_port=14317,
        probe_timeout=1.0,
    )

    health = await check_collector(config)

    assert health.available is True
    assert health.endpoint == 'http://collector.local:14317'
    assert (seen['host'], seen['port']) == ('collector.local', 14317)
    assert seen['closed'] is True


async def test_register_provider_receives_effective_grpc_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    """`_register_provider` передаёт exporter'у тот же gRPC endpoint, что проверяет probe."""
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: PLC0415 - тестовый экспортёр

    seen: dict[str, Any] = {}

    def _fake_builder(descriptor: Any, session: Any = None) -> Any:
        del session
        seen['endpoint'] = descriptor.endpoint
        seen['protocol'] = descriptor.protocol
        return InMemorySpanExporter()

    monkeypatch.setattr(
        'src.infrastructure.observability.phoenix_backend.build_otlp_exporter',
        _fake_builder,
    )
    config = PhoenixTracingConfig(
        collector_endpoint='http://collector.local:6006',
        protocol='grpc',
        default_grpc_port=14317,
        mask_spans=False,
    )

    provider = _register_provider(config)
    try:
        assert seen['endpoint'] == 'http://collector.local:14317'
        assert seen['protocol'] == 'grpc'
    finally:
        provider.shutdown()


def test_ca_resolver_accepts_only_otel_variable(tmp_path: Path) -> None:
    """CA из одного OTEL_EXPORTER_OTLP_CERTIFICATE применяется и к probe, и к экспортёру."""
    cert = _cert_file(tmp_path)

    resolution = resolve_ca_certificate(env={'OTEL_EXPORTER_OTLP_CERTIFICATE': cert})

    assert resolution.path == cert
    assert resolution.source == 'OTEL_EXPORTER_OTLP_CERTIFICATE'
    assert resolution.error is None


def test_ca_resolver_requires_same_path_when_both_variables_set(tmp_path: Path) -> None:
    """Оба заданных пути допустимы только при совпадении; конфликт — явная ошибка."""
    first = _cert_file(tmp_path, 'first.pem')
    second = _cert_file(tmp_path, 'second.pem')
    same = resolve_ca_certificate(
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

    assert same.path == first
    assert same.source == 'PHOENIX_CA_CERTIFICATE'
    assert same.error is None
    assert conflict.path is None
    assert conflict.error == 'conflict'


def test_ca_resolver_rejects_missing_and_unreadable_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отсутствующий и нечитаемый CA — ошибка конфигурации, а не тихий откат."""
    missing = resolve_ca_certificate(env={'PHOENIX_CA_CERTIFICATE': str(tmp_path / 'missing.pem')})
    cert = _cert_file(tmp_path)
    monkeypatch.setattr('src.agent_core.agent_tracing.ca.os.access', lambda path, mode: False)
    unreadable = resolve_ca_certificate(env={'PHOENIX_CA_CERTIFICATE': cert})

    assert missing.error == 'missing'
    assert unreadable.error == 'unreadable'


async def test_probe_http_uses_otel_ca_from_resolver(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HTTP health-check доверяет CA из OTEL_EXPORTER_OTLP_CERTIFICATE без PHOENIX-переменной."""
    cert = _cert_file(tmp_path)
    monkeypatch.setenv('OTEL_EXPORTER_OTLP_CERTIFICATE', cert)
    seen_cafile: list[str | None] = []
    monkeypatch.setattr(
        collector_module.ssl,
        'create_default_context',
        lambda *, cafile=None: seen_cafile.append(cafile) or object(),
    )

    class _Response:
        def raise_for_status(self) -> None:
            return None

    class _Client:
        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *_: object) -> bool:
            return False

        async def get(self, path: str) -> _Response:
            del path
            return _Response()

    monkeypatch.setattr(collector_module, 'create_async_http_factory', lambda **kwargs: _Client())
    config = PhoenixTracingConfig(collector_endpoint='https://collector.local:6006')

    available, detail = await collector_module._probe_http(config)

    assert available is True
    assert detail is None
    assert seen_cafile == [cert]


def test_register_provider_passes_ca_to_exporter_without_touching_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Разрешённый CA попадает в exporter явно, а env процесса не меняется."""
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: PLC0415 - тестовый экспортёр

    cert = _cert_file(tmp_path)
    seen: dict[str, Any] = {}

    def _fake_builder(descriptor: Any, session: Any = None) -> Any:
        del session
        seen['certificate_path'] = descriptor.certificate_path
        return InMemorySpanExporter()

    monkeypatch.setattr(
        'src.infrastructure.observability.phoenix_backend.build_otlp_exporter',
        _fake_builder,
    )
    config = PhoenixTracingConfig(ca_certificate=cert, mask_spans=False)

    provider = _register_provider(config)
    try:
        assert seen['certificate_path'] == cert
        assert 'OTEL_EXPORTER_OTLP_CERTIFICATE' not in tracing_module.os.environ
    finally:
        provider.shutdown()


def test_register_provider_rejects_conflicting_ca_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Расхождение PHOENIX_CA_CERTIFICATE и OTEL_EXPORTER_OTLP_CERTIFICATE не проходит скрытно."""
    first = _cert_file(tmp_path, 'first.pem')
    second = _cert_file(tmp_path, 'second.pem')
    monkeypatch.setenv('OTEL_EXPORTER_OTLP_CERTIFICATE', second)

    def _fake_register(**kwargs: Any) -> Any:
        del kwargs
        raise AssertionError('register не должен вызываться при конфликте CA')

    monkeypatch.setattr('phoenix.otel.register', _fake_register)
    config = PhoenixTracingConfig(ca_certificate=first, mask_spans=False)

    with pytest.raises(TracingError):
        _register_provider(config)


def test_preflight_uses_resolver_for_ca_and_blocks_missing_or_conflicting(tmp_path: Path) -> None:
    """Preflight принимает OTEL-only существующий CA, но блокирует отсутствующий/конфликт."""
    cert = _cert_file(tmp_path, 'first.pem')
    other = _cert_file(tmp_path, 'second.pem')
    base = {
        'APP_ENV': 'prod',
        'SISYPHUS_WORKER_LOCK_DSN': 'postgresql://lock@db:5432/app',
        'SISYPHUS_SESSION_COOKIE_SECURE': '1',
        'REFLEX_SECRET_KEY': '0123456789abcdef' * 4,
        'APPLICATION_KEY': 'prod-master-passphrase',
        'STORAGE_S3__ACCESS_KEY': 'prod-s3-access',
        'STORAGE_S3__SECRET_KEY': 'prod-s3-secret',
        'SISYPHUS_S3_ACCESS_KEY': 'prod-s3-access',
        'SISYPHUS_S3_SECRET_KEY': 'prod-s3-secret',
        'PHOENIX_ENABLED': 'true',
        'PHOENIX_API_KEY': 'key',
    }

    def _status(env: Mapping[str, str]) -> str:
        status = next(item['status'] for item in evaluate_env(env) if item['check'] == 'phoenix_ca')
        assert isinstance(status, str)
        return status

    assert _status({**base, 'OTEL_EXPORTER_OTLP_CERTIFICATE': cert}) == 'ok'
    assert _status({**base, 'PHOENIX_CA_CERTIFICATE': str(tmp_path / 'missing.pem')}) == 'blocked'
    assert (
        _status(
            {
                **base,
                'PHOENIX_CA_CERTIFICATE': cert,
                'OTEL_EXPORTER_OTLP_CERTIFICATE': other,
            }
        )
        == 'blocked'
    )


def test_resolution_dataclass_defaults_are_empty() -> None:
    """Пустой результат resolver'а не содержит пути/источника/ошибки."""
    resolution = CaCertificateResolution()

    assert resolution.path is None
    assert resolution.source is None
    assert resolution.error is None
