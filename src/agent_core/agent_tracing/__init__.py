"""Слой трейсинга агентного ядра на OpenTelemetry / OpenInference.

Ядро vendor-neutral: политика и exporter приходят через backend-адаптер, а
маскирование и жизненный цикл провайдера остаются здесь. Совместимые имена
`PhoenixTracingConfig`, CA-resolver и probe сохранены для переходного периода.
"""

from src.agent_core.agent_tracing import ca as _ca, tracing as _tracing
from src.agent_core.agent_tracing.ca import (
    OTEL_CA_CERTIFICATE_ENV,
    CaCertificateResolution,
    configure_primary_ca_env,
    resolve_ca_certificate,
)
from src.agent_core.agent_tracing.collector import CollectorHealth, check_collector
from src.agent_core.agent_tracing.context import (
    current_trace_id,
    current_traceparent,
    run_span_context,
    trace_context,
)
from src.agent_core.agent_tracing.errors import (
    CollectorUnavailableError,
    TracingError,
    TracingNotInstalledError,
)
from src.agent_core.agent_tracing.masking import (
    MaskingSpanExporter,
    SemanticMappingSpanExporter,
    attach_masking_exporter,
    mask_readable_span,
)
from src.agent_core.agent_tracing.policy import (
    ExporterDescriptor,
    ExporterPlan,
    TracingBackend,
    TracingBackendPort,
    TracingPolicy,
)
from src.agent_core.agent_tracing.settings import PhoenixTracingConfig
from src.agent_core.agent_tracing.tracing import (
    SCHEDULE_DELAY_ENV,
    SERVICE_VERSION_ENV,
    TracingHandle,
    capture_content_enabled,
    current_handle,
    flush_tracing,
    is_tracing_enabled,
    set_default_backend_resolver,
    setup_tracing,
    shutdown_tracing,
)
from src.infrastructure.config.observability import CA_PRIMARY_ENV, PHOENIX_CA_CERTIFICATE_ENV

_ca.configure_primary_ca_env(CA_PRIMARY_ENV)
_ca.PHOENIX_CA_CERTIFICATE_ENV = PHOENIX_CA_CERTIFICATE_ENV  # ty: ignore[missing-attribute] - совместимый alias
_ca.CA_PRIMARY_ENV = CA_PRIMARY_ENV  # ty: ignore[missing-attribute] - совместимый alias

#: Совместимый источник конфига по умолчанию: прежний Phoenix-конфиг.
_tracing._set_default_loaders(
    PhoenixTracingConfig.load,
    lambda: PhoenixTracingConfig.load().capture_content,
)

__all__ = [
    'CA_PRIMARY_ENV',
    'OTEL_CA_CERTIFICATE_ENV',
    'PHOENIX_CA_CERTIFICATE_ENV',
    'SCHEDULE_DELAY_ENV',
    'SERVICE_VERSION_ENV',
    'CaCertificateResolution',
    'CollectorHealth',
    'CollectorUnavailableError',
    'ExporterDescriptor',
    'ExporterPlan',
    'MaskingSpanExporter',
    'PhoenixTracingConfig',
    'SemanticMappingSpanExporter',
    'TracingBackend',
    'TracingBackendPort',
    'TracingError',
    'TracingHandle',
    'TracingNotInstalledError',
    'TracingPolicy',
    'attach_masking_exporter',
    'capture_content_enabled',
    'check_collector',
    'current_handle',
    'current_trace_id',
    'current_traceparent',
    'flush_tracing',
    'is_tracing_enabled',
    'mask_readable_span',
    'resolve_ca_certificate',
    'run_span_context',
    'set_default_backend_resolver',
    'setup_tracing',
    'shutdown_tracing',
    'trace_context',
]
