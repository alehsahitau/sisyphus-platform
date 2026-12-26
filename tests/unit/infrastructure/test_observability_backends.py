"""SPI backend'ов наблюдаемости: OTLP-путь, маскирование, feedback и деградация."""

from __future__ import annotations

import ast
import json
import logging
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import SecretStr

from src.agent_core.agent_tracing import (
    CollectorUnavailableError,
    ExporterDescriptor,
    ExporterPlan,
    MaskingSpanExporter,
    TracingPolicy,
    run_span_context,
    setup_tracing,
    shutdown_tracing,
)
from src.agent_core.agent_tracing.collector import CollectorHealth
from src.agent_core.agent_tracing.errors import TracingNotInstalledError
from src.agent_core.agent_tracing.tracing import _register_provider
from src.infrastructure.config.observability import (
    LangfuseSection,
    MLflowSection,
    ObservabilityConfig,
    OpikSection,
    PhoenixTracingConfig,
)
from src.infrastructure.observability import (
    BackendCapabilities,
    BaseObservabilityBackend,
    LangfuseBackend,
    LangfuseFeedbackSink,
    MLflowBackend,
    ObservabilityBackend,
    OpikBackend,
    PhoenixBackend,
    available_backends,
    get_backend,
)
from src.infrastructure.observability.otlp import build_otlp_exporter
from src.infrastructure.observability.phoenix_annotations import PhoenixFeedbackAnnotator

if TYPE_CHECKING:
    from collections.abc import Sequence

REPO_ROOT = Path(__file__).resolve().parents[3]
_TRACE = 'a' * 32
_RUN = 'run-1'


class _FakeResponse:
    """Минимальный ответ requests-сессии для OTLP HTTP exporter."""

    status_code = 200
    reason = 'OK'
    content = b''

    def __init__(self) -> None:
        self.headers: dict[str, str] = {}


class _FakeSession:
    """Fake `requests.Session`, записывающая OTLP-запросы без сети."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.verify: Any = True
        self.cert: Any = None
        self.closed = False

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        data: bytes | None = None,
        allow_redirects: bool | None = None,
    ) -> _FakeResponse:
        """Запомнить HTTP-запрос и вернуть успешный ответ."""
        del timeout
        self.requests.append(
            {
                'method': method,
                'url': url,
                'headers': dict(headers or {}),
                'data': data or b'',
                'allow_redirects': allow_redirects,
            }
        )
        return _FakeResponse()

    def close(self) -> None:
        """Отметить закрытие сессии."""
        self.closed = True


class _RecordingExporter(SpanExporter):
    """Exporter, сохраняющий полученные спаны и события порядка вызовов."""

    def __init__(self, events: list[str] | None = None) -> None:
        self.spans: list[ReadableSpan] = []
        self.events = events if events is not None else []
        self.export_calls = 0

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        """Запомнить спаны и вернуть успех."""
        self.export_calls += 1
        self.events.append('export')
        self.spans.extend(spans)
        return SpanExportResult.SUCCESS

    def shutdown(self) -> None:
        """Ничего не освобождать."""
        return


class _FailingExporter(SpanExporter):
    """Exporter, падающий на каждой отправке."""

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        """Поднять ошибку экспорта."""
        del spans
        raise RuntimeError('exporter down')

    def shutdown(self) -> None:
        """Ничего не освобождать."""
        return


class _FakeBackend(BaseObservabilityBackend):
    """Настраиваемый backend для проверки ядра без сети."""

    id = 'fake'
    display_name = 'Fake'
    capabilities = BackendCapabilities(spans=True, feedback=False, trace_lookup=False)

    def __init__(
        self,
        exporter: SpanExporter,
        *,
        semantic_mapping: Any = None,
        health: CollectorHealth | None = None,
        prepare_error: Exception | None = None,
    ) -> None:
        super().__init__(None)
        self._exporter = exporter
        self._mapper = semantic_mapping
        self._health = health
        self._prepare_error = prepare_error

    def describe_exporter(self, policy: TracingPolicy) -> ExporterDescriptor:
        del policy
        return ExporterDescriptor(
            endpoint='http://fake-collector/v1/traces',
            display_name=self.display_name,
            backend_id=self.id,
        )

    async def probe(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> CollectorHealth | None:
        del policy, descriptor
        return self._health

    def prepare_exporter(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> ExporterPlan:
        del policy, descriptor
        if self._prepare_error is not None:
            raise self._prepare_error
        return ExporterPlan(exporter=self._exporter, semantic_mapping=self._mapper)

    def semantic_mapping(self) -> Any:
        return self._mapper


@pytest.mark.parametrize(
    ('backend_id', 'expected_endpoint', 'expected_headers'),
    [
        (
            'langfuse',
            'https://langfuse.example/api/public/otel/v1/traces',
            {
                'Authorization': 'Bearer sk-lf-secret',
                'langfuse-project-id': 'project-1',
                'x-langfuse-ingestion-version': '4',
            },
        ),
        (
            'mlflow',
            'https://mlflow.example/v1/traces',
            {'x-mlflow-experiment-id': '42', 'x-mlflow-workspace': 'team-a'},
        ),
        (
            'opik',
            'https://opik.example/api/v1/private/otel/v1/traces',
            {'Authorization': 'opik-key', 'projectName': 'project-1', 'Comet-Workspace': 'workspace-1'},
        ),
    ],
)
def test_otlp_backends_send_expected_endpoint_headers_and_masked_payload(
    backend_id: str,
    expected_endpoint: str,
    expected_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Каждый backend шлёт OTLP на свой endpoint с заголовками и маскированными спанами."""
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (  # noqa: PLC0415 - проверка protobuf payload
        ExportTraceServiceRequest,
    )

    fake_session = _FakeSession()
    if backend_id == 'langfuse':
        config = ObservabilityConfig(
            backend='langfuse',
            batch=False,
            mask_spans=True,
            langfuse=LangfuseSection(
                base_url='https://langfuse.example',
                secret_key=SecretStr('sk-lf-secret'),
                project_id='project-1',
            ),
        )
        backend: Any = LangfuseBackend(config=config, session=fake_session)
    elif backend_id == 'mlflow':
        config = ObservabilityConfig(
            backend='mlflow',
            batch=False,
            mask_spans=True,
            mlflow=MLflowSection(
                base_url='https://mlflow.example/',
                experiment_id='42',
                workspace='team-a',
            ),
        )
        backend = MLflowBackend(config=config, session=fake_session)
    else:
        config = ObservabilityConfig(
            backend='opik',
            batch=False,
            mask_spans=True,
            opik=OpikSection(
                base_url='https://opik.example',
                api_key=SecretStr('opik-key'),
                project_name='project-1',
                workspace='workspace-1',
            ),
        )
        backend = OpikBackend(config=config, session=fake_session)
    policy = config.to_tracing_policy()
    descriptor = backend.describe_exporter(policy)
    assert descriptor.endpoint == expected_endpoint
    assert dict(descriptor.headers) == expected_headers

    # Стандартные OTLP env не должны протекать в явные настройки нового backend'а.
    monkeypatch.setenv('OTEL_EXPORTER_OTLP_HEADERS', 'x-leak=1')
    provider = _register_provider(policy, backend, descriptor)
    try:
        tracer = provider.get_tracer('test.observability')
        with tracer.start_as_current_span('llm.completion') as span:
            span.set_attribute('custom.note', 'Заметка ivan@example.com, телефон +7 999 123-45-67')
    finally:
        provider.shutdown()

    assert len(fake_session.requests) == 1
    request = fake_session.requests[0]
    assert request['method'] == 'POST'
    assert request['url'] == expected_endpoint
    lower_headers = {key.lower(): value for key, value in request['headers'].items()}
    for key, value in expected_headers.items():
        assert lower_headers[key.lower()] == value
    assert 'x-leak' not in lower_headers
    payload = request['data']
    assert b'ivan@example.com' not in payload
    assert b'+7 999 123-45-67' not in payload
    assert b'<EMAIL>' in payload
    parsed = ExportTraceServiceRequest()
    parsed.ParseFromString(payload)
    spans = [
        span
        for resource_spans in parsed.resource_spans
        for scope_spans in resource_spans.scope_spans
        for span in scope_spans.spans
    ]
    assert len(spans) == 1


def test_pipeline_applies_semantic_mapping_before_masking_and_blocks_bypass() -> None:
    """Mapping адаптера идёт до маскирования; exporter ядра всегда обёрнут в mask."""
    events: list[str] = []
    exporter = _RecordingExporter(events)
    policy = TracingPolicy(
        enabled=True,
        backend='fake',
        probe=False,
        batch=False,
        flush_timeout_ms=1000,
        mask_spans=True,
        capture_content=False,
        service_name='test',
    )

    def _mapping(spans: Sequence[ReadableSpan]) -> Sequence[ReadableSpan]:
        events.append('mapping')
        mapped: list[ReadableSpan] = []
        for span in spans:
            attrs = dict(span.attributes or {})
            attrs['mapped.contact'] = 'mapped@example.com'
            mapped.append(
                ReadableSpan(
                    name=span.name,
                    context=span.context,
                    parent=span.parent,
                    resource=span.resource,
                    attributes=attrs,
                    events=span.events,
                    links=span.links,
                    kind=span.kind,
                    status=span.status,
                    start_time=span.start_time,
                    end_time=span.end_time,
                    instrumentation_scope=span.instrumentation_scope,
                )
            )
        return mapped

    backend = _FakeBackend(exporter, semantic_mapping=_mapping)
    provider = _register_provider(policy, backend, backend.describe_exporter(policy))
    try:
        processor = provider._active_span_processor._span_processors[0]
        wrapped = processor.span_exporter
        assert isinstance(wrapped, MaskingSpanExporter)
        tracer = provider.get_tracer('test.mapping')
        with tracer.start_as_current_span('llm.completion') as span:
            span.set_attribute('custom.note', 'Заметка ivan@example.com')
    finally:
        provider.shutdown()

    assert events == ['mapping', 'export']
    assert exporter.export_calls == 1
    received = exporter.spans[0]
    attrs = dict(received.attributes or {})
    assert attrs['mapped.contact'] == '<EMAIL>'
    assert attrs['custom.note'] == 'Заметка <EMAIL>'


def test_semantic_mapping_failure_is_fail_closed() -> None:
    """Сбой semantic mapping не передаёт спаны в exporter."""
    exporter = _RecordingExporter()

    def _broken_mapping(spans: Sequence[ReadableSpan]) -> Sequence[ReadableSpan]:
        del spans
        raise RuntimeError('mapping failed')

    backend = _FakeBackend(exporter, semantic_mapping=_broken_mapping)
    policy = TracingPolicy(
        enabled=True,
        backend='fake',
        probe=False,
        batch=False,
        mask_spans=True,
        capture_content=False,
    )
    provider = _register_provider(policy, backend, backend.describe_exporter(policy))
    try:
        tracer = provider.get_tracer('test.mapping.failure')
        with tracer.start_as_current_span('llm.completion'):
            pass
    finally:
        provider.shutdown()

    assert exporter.export_calls == 0


def test_masking_failure_is_fail_closed_for_core_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой маскирования отменяет экспорт и не ломает сценарий."""
    exporter = _RecordingExporter()
    backend = _FakeBackend(exporter)
    policy = TracingPolicy(
        enabled=True,
        backend='fake',
        probe=False,
        batch=False,
        mask_spans=True,
        capture_content=False,
    )
    provider = _register_provider(policy, backend, backend.describe_exporter(policy))
    monkeypatch.setattr(
        'src.agent_core.agent_tracing.masking.mask_readable_span',
        lambda span: (_ for _ in ()).throw(RuntimeError('boom')),
    )
    try:
        tracer = provider.get_tracer('test.masking.failure')
        with tracer.start_as_current_span('llm.completion'):
            pass
    finally:
        provider.shutdown()

    assert exporter.export_calls == 0


def test_backend_capabilities_and_feedback_sinks() -> None:
    """Capabilities отражают feedback: Phoenix/Langfuse да, MLflow/Opik нет."""
    config = ObservabilityConfig(backend='langfuse', langfuse=LangfuseSection(secret_key=SecretStr('secret')))
    langfuse = LangfuseBackend(config=config)
    mlflow = MLflowBackend(config=ObservabilityConfig(backend='mlflow', mlflow=MLflowSection()))
    opik = OpikBackend(config=ObservabilityConfig(backend='opik', opik=OpikSection()))

    assert isinstance(langfuse, ObservabilityBackend)
    assert langfuse.capabilities.feedback is True
    assert mlflow.capabilities.feedback is False
    assert mlflow.capabilities.feedback_reason
    assert opik.capabilities.feedback is False
    assert opik.capabilities.feedback_reason == 'trace_id_mapping_unconfirmed'
    assert mlflow.feedback_sink() is None
    assert opik.feedback_sink() is None
    assert isinstance(langfuse.feedback_sink(), LangfuseFeedbackSink)

    phoenix_cfg = PhoenixTracingConfig(
        enabled=True,
        feedback_annotations_enabled=True,
        collector_endpoint='https://phoenix.example:6006',
    )
    phoenix = PhoenixBackend(phoenix_cfg)
    assert phoenix.capabilities.feedback is True
    assert isinstance(phoenix.feedback_sink(), PhoenixFeedbackAnnotator)
    assert PhoenixBackend(PhoenixTracingConfig()).feedback_sink() is None


def test_langfuse_feedback_payload_allowlist_and_http_post() -> None:
    """Scores API получает только allowlist-поля и Bearer-секрет."""
    payload = LangfuseFeedbackSink.build_payload(trace_id=_TRACE, run_id=_RUN, rating=-1)
    assert set(payload) <= {'id', 'traceId', 'name', 'value', 'dataType', 'metadata'}
    assert set(payload['metadata']) == {'run_id'}
    assert payload['traceId'] == _TRACE
    assert payload['value'] == -1
    serialized = json.dumps(payload, ensure_ascii=False)
    for forbidden in ('user_id', 'text', 'message', 'prompt', 'email', 'attachment', 'explanation', 'comment'):
        assert forbidden not in serialized
    with pytest.raises(ValueError, match='Неподдерживаемая оценка'):
        LangfuseFeedbackSink.build_payload(trace_id=_TRACE, run_id=_RUN, rating=2)

    seen: dict[str, Any] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        seen['url'] = str(request.url)
        seen['headers'] = {key.lower(): value for key, value in request.headers.items()}
        seen['json'] = json.loads(request.content.decode('utf-8'))
        return httpx.Response(200, json={'ok': True})

    sink = LangfuseFeedbackSink(
        base_url='https://langfuse.example',
        secret_key=SecretStr('sk-lf-secret'),
        transport=httpx.MockTransport(_handler),
    )

    import asyncio  # noqa: PLC0415 - синхронный тестовый вызов

    asyncio.run(sink.annotate(trace_id=_TRACE, run_id=_RUN, rating=1))

    assert seen['url'] == 'https://langfuse.example/api/public/scores'
    assert seen['headers']['authorization'] == 'Bearer sk-lf-secret'
    assert seen['json']['traceId'] == _TRACE
    assert seen['json']['value'] == 1


def test_langfuse_feedback_failure_is_fail_open(caplog: pytest.LogCaptureFixture) -> None:
    """Ошибка публикации оценки в Langfuse остаётся WARNING без исключения."""

    def _handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(500)

    sink = LangfuseFeedbackSink(
        base_url='https://langfuse.example',
        secret_key=SecretStr('sk-lf-secret'),
        transport=httpx.MockTransport(_handler),
    )

    import asyncio  # noqa: PLC0415 - синхронный тестовый вызов

    with caplog.at_level(logging.WARNING):
        asyncio.run(sink.annotate(trace_id=_TRACE, run_id=_RUN, rating=1))

    warnings = [record for record in caplog.records if record.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert warnings[0].__dict__.get('reason') == 'http_status'


async def test_required_and_optional_startup_degrade_cleanly() -> None:
    """`required` поднимает отказ, optional возвращает выключенный handle."""
    await shutdown_tracing()
    health = CollectorHealth(endpoint='http://fake-collector/v1/traces', available=False, detail='collector down')
    exporter = InMemorySpanExporter()
    required_policy = TracingPolicy(
        enabled=True,
        backend='fake',
        required=True,
        probe=True,
        batch=True,
        mask_spans=True,
        capture_content=False,
    )

    with pytest.raises(CollectorUnavailableError, match='недоступен'):
        await setup_tracing(required_policy, backend=_FakeBackend(exporter, health=health), force=True)
    await shutdown_tracing()

    optional_policy = replace(required_policy, required=False)
    handle = await setup_tracing(optional_policy, backend=_FakeBackend(exporter, health=health), force=True)
    try:
        assert handle.enabled is False
        assert handle.reason == 'collector down'
    finally:
        await shutdown_tracing()


async def test_exporter_failure_does_not_change_scenario_result() -> None:
    """Исключение exporter'а не превращается в ошибку пользовательского сценария."""
    await shutdown_tracing()
    policy = TracingPolicy(
        enabled=True,
        backend='fake',
        required=False,
        probe=False,
        batch=False,
        mask_spans=False,
        capture_content=False,
    )
    handle = await setup_tracing(policy, backend=_FakeBackend(_FailingExporter()), force=True)
    try:
        assert handle.enabled is True
        observed: list[str] = []
        with run_span_context(metadata={'run_id': 'run-1', 'phase': 'execute'}):
            observed.append('scenario-ok')
        assert observed == ['scenario-ok']
    finally:
        await shutdown_tracing()


async def test_prepare_error_respects_required_flag() -> None:
    """Ошибка подготовки exporter'а падает при required=True и отключает слой иначе."""
    await shutdown_tracing()
    policy = TracingPolicy(
        enabled=True,
        backend='fake',
        required=True,
        probe=False,
        batch=True,
        mask_spans=True,
        capture_content=False,
    )
    failure = TracingNotInstalledError('opentelemetry-exporter-otlp-proto-http', 'экспорта трейсов')
    with pytest.raises(TracingNotInstalledError):
        await setup_tracing(policy, backend=_FakeBackend(InMemorySpanExporter(), prepare_error=failure), force=True)
    await shutdown_tracing()

    handle = await setup_tracing(
        replace(policy, required=False),
        backend=_FakeBackend(InMemorySpanExporter(), prepare_error=failure),
        force=True,
    )
    try:
        assert handle.enabled is False
    finally:
        await shutdown_tracing()


def test_registry_is_lazy_and_returns_adapters() -> None:
    """Реестр импортирует адаптеры лениво и возвращает нужный backend."""
    source = Path('src/infrastructure/observability/registry.py').read_text(encoding='utf-8')
    tree = ast.parse(source)
    modules: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    assert not any(module.split('.')[0] in {'phoenix', 'langfuse', 'mlflow', 'opik'} for module in modules)
    assert set(available_backends()) == {'phoenix', 'langfuse', 'mlflow', 'opik'}
    assert get_backend('langfuse', config=ObservabilityConfig()).id == 'langfuse'
    assert get_backend('phoenix', config=ObservabilityConfig()).id == 'phoenix'
    with pytest.raises(ValueError, match='Неизвестный backend'):
        get_backend('unknown', config=ObservabilityConfig())


def test_importing_observability_package_does_not_import_vendor_sdks() -> None:
    """Загрузка пакета наблюдаемости не тянет vendor SDK до выбора backend'а."""
    code = (
        'import sys, src.infrastructure.observability; '
        "print(','.join(sorted(name for name in sys.modules if name.split('.')[0] in "
        "{'phoenix', 'langfuse', 'mlflow', 'opik'})))"
    )
    result = subprocess.run(  # noqa: S603 - фиксированная команда без пользовательского ввода
        [sys.executable, '-c', code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == ''


def test_otlp_builder_supports_http_and_grpc_descriptors() -> None:
    """Общий OTLP-путь умеет HTTP/protobuf и gRPC без сетевых вызовов."""
    http_descriptor = ExporterDescriptor(
        endpoint='http://collector.example/v1/traces',
        protocol='http/protobuf',
        headers={'x-test': '1'},
        isolate_env=True,
    )
    session = _FakeSession()
    http_exporter = build_otlp_exporter(http_descriptor, session=session)
    assert callable(http_exporter.export)
    http_exporter.shutdown()

    grpc_descriptor = ExporterDescriptor(
        endpoint='http://collector.example:4317',
        protocol='grpc',
        headers={'x-test': '1'},
        isolate_env=True,
    )
    grpc_exporter = build_otlp_exporter(grpc_descriptor)
    assert callable(grpc_exporter.export)
    grpc_exporter.shutdown()
