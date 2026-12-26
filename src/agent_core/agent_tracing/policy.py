"""Нейтральные контракты трейсинга: политика, описание exporter'а и порт backend'а.

Ядро не знает конкретных SDK и backend-специфичных env-имён. Composition root
передаёт `TracingPolicy` и адаптер, реализующий `TracingBackend`; адаптер
описывает endpoint/протокол/заголовки и готовит exporter с необязательным
semantic mapping. Маскирование остаётся обязательным слоем ядра.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol

from opentelemetry.sdk.trace import ReadableSpan

if TYPE_CHECKING:
    from opentelemetry.sdk.trace.export import SpanExporter

#: Протокол OTLP-экспорта, поддерживаемый ядром.
type ExportProtocol = Literal['http/protobuf', 'grpc']

#: Функция семантического преобразования спанов backend-адаптера.
type SpanMapper = Callable[[Sequence[ReadableSpan]], Sequence[ReadableSpan]]


@dataclass(frozen=True, slots=True)
class TracingPolicy:
    """Нейтральная политика жизненного цикла и приватности трейсинга."""

    enabled: bool = False
    backend: str = ''
    required: bool = False
    batch: bool = True
    batch_schedule_delay_ms: int = 5000
    flush_timeout_ms: int = 5000
    periodic_flush_interval_ms: int = 0
    capture_content: bool = False
    mask_spans: bool = True
    auto_instrument: bool = False
    instrument_langchain: bool = True
    quiet_exporter_logs: bool = True
    exporter_loggers: tuple[str, ...] = ('opentelemetry.exporter.otlp', 'opentelemetry.sdk.trace.export')
    exporter_log_level: str = 'WARNING'
    probe: bool = True
    probe_timeout: float = 2.0
    readiness_attempts: int = 10
    service_name: str = 'sisyphus'
    project_name: str = ''
    endpoint: str = ''
    ui_url: str | None = None


@dataclass(frozen=True, slots=True)
class ExporterDescriptor:
    """Описание OTLP-назначения, которое строит backend-адаптер."""

    endpoint: str
    protocol: ExportProtocol = 'http/protobuf'
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    certificate_path: str | None = None
    timeout_seconds: float | None = None
    resource_attributes: Mapping[str, str] = field(default_factory=dict)
    project_name: str = ''
    ui_url: str | None = None
    display_name: str = 'коллектор'
    backend_id: str = ''
    isolate_env: bool = False


@dataclass(frozen=True, slots=True)
class ExporterPlan:
    """Результат подготовки exporter'а: транспорт и необязательный mapping."""

    exporter: SpanExporter
    semantic_mapping: SpanMapper | None = None


class TracingBackend(Protocol):
    """Минимальный контракт backend'а, который использует нейтральное ядро."""

    @property
    def id(self) -> str:
        """Идентификатор backend'а."""
        ...

    @property
    def display_name(self) -> str:
        """Человекочитаемое имя для логов без vendor-литералов в ядре."""
        ...

    def describe_exporter(self, policy: TracingPolicy) -> ExporterDescriptor:
        """Описать endpoint/протокол/ресурс для exporter'а."""
        ...

    async def probe(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> Any:
        """Необязательная проверка доступности коллектора."""
        ...

    def prepare_exporter(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> ExporterPlan:
        """Создать exporter и semantic mapping для одного запуска."""
        ...

    async def close(self) -> None:
        """Освободить ресурсы адаптера при остановке трейсинга."""
        ...


def policy_from_config_like(config: Any) -> TracingPolicy:
    """Собрать нейтральную политику из объекта с общими полями."""
    if isinstance(config, TracingPolicy):
        return config
    try:
        probe_enabled = bool(config.probe)
    except AttributeError:
        probe_enabled = True
    return TracingPolicy(
        enabled=bool(getattr(config, 'enabled', False)),
        backend=str(getattr(config, 'backend', '') or ''),
        required=bool(getattr(config, 'required', False)),
        batch=bool(getattr(config, 'batch', True)),
        batch_schedule_delay_ms=int(getattr(config, 'batch_schedule_delay_ms', 5000)),
        flush_timeout_ms=int(getattr(config, 'flush_timeout_ms', 5000)),
        periodic_flush_interval_ms=int(getattr(config, 'periodic_flush_interval_ms', 0)),
        capture_content=bool(getattr(config, 'capture_content', False)),
        mask_spans=bool(getattr(config, 'mask_spans', True)),
        auto_instrument=bool(getattr(config, 'auto_instrument', False)),
        instrument_langchain=bool(getattr(config, 'instrument_langchain', True)),
        quiet_exporter_logs=bool(getattr(config, 'quiet_exporter_logs', True)),
        exporter_loggers=tuple(
            getattr(config, 'exporter_loggers', ('opentelemetry.exporter.otlp', 'opentelemetry.sdk.trace.export'))
        ),
        exporter_log_level=str(getattr(config, 'exporter_log_level', 'WARNING')),
        probe=probe_enabled,
        probe_timeout=float(getattr(config, 'probe_timeout', 2.0)),
        readiness_attempts=int(getattr(config, 'readiness_attempts', 10)),
        service_name=str(getattr(config, 'service_name', 'sisyphus')),
        project_name=str(getattr(config, 'project_name', '') or ''),
        endpoint=str(getattr(config, 'endpoint', '') or ''),
        ui_url=getattr(config, 'ui_url', None),
    )


#: Совместимое имя контракта backend'а.
TracingBackendPort = TracingBackend

__all__ = [
    'ExportProtocol',
    'ExporterDescriptor',
    'ExporterPlan',
    'SpanMapper',
    'TracingBackend',
    'TracingBackendPort',
    'TracingPolicy',
    'policy_from_config_like',
]
