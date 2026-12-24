"""Слой трейсинга агентного ядра на Arize Phoenix (OpenTelemetry / OpenInference).

Основной вход — `setup_tracing()`; при недоступном коллекторе слой остаётся
выключенным и приложение работает без спанов.
"""

from src.agent_core.agent_tracing.ca import (
    OTEL_CA_CERTIFICATE_ENV,
    PHOENIX_CA_CERTIFICATE_ENV,
    CaCertificateResolution,
    resolve_ca_certificate,
)
from src.agent_core.agent_tracing.collector import (
    CollectorHealth,
    check_collector,
    close_local_collector,
    launch_local_collector,
    local_session_url,
)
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
    attach_masking_exporter,
    mask_readable_span,
)
from src.agent_core.agent_tracing.settings import PhoenixTracingConfig
from src.agent_core.agent_tracing.tracing import (
    TracingHandle,
    current_handle,
    flush_tracing,
    is_tracing_enabled,
    setup_tracing,
    shutdown_tracing,
)

__all__ = [
    'OTEL_CA_CERTIFICATE_ENV',
    'PHOENIX_CA_CERTIFICATE_ENV',
    'CaCertificateResolution',
    'CollectorHealth',
    'CollectorUnavailableError',
    'MaskingSpanExporter',
    'PhoenixTracingConfig',
    'TracingError',
    'TracingHandle',
    'TracingNotInstalledError',
    'attach_masking_exporter',
    'check_collector',
    'close_local_collector',
    'current_handle',
    'current_trace_id',
    'current_traceparent',
    'flush_tracing',
    'is_tracing_enabled',
    'launch_local_collector',
    'local_session_url',
    'mask_readable_span',
    'resolve_ca_certificate',
    'run_span_context',
    'setup_tracing',
    'shutdown_tracing',
    'trace_context',
]
