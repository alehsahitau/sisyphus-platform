"""Слой трейсинга агентного ядра на Arize Phoenix (OpenTelemetry / OpenInference).

Основной вход — `setup_tracing()`; при недоступном коллекторе слой остаётся
выключенным и приложение работает без спанов.
"""

from src.agent_core.agent_tracing.collector import (
    CollectorHealth,
    check_collector,
    close_local_collector,
    launch_local_collector,
    local_session_url,
)
from src.agent_core.agent_tracing.context import (
    current_trace_id,
    run_span_context,
    suppressed_tracing,
    trace_context,
)
from src.agent_core.agent_tracing.errors import (
    CollectorUnavailableError,
    TracingError,
    TracingNotInstalledError,
)
from src.agent_core.agent_tracing.masking import (
    MaskingSpanExporter,
    MaskingSpanProcessor,
    attach_masking_exporter,
    attach_masking_processor,
    mask_readable_span,
    mask_span_in_place,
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
    'CollectorHealth',
    'CollectorUnavailableError',
    'MaskingSpanExporter',
    'MaskingSpanProcessor',
    'PhoenixTracingConfig',
    'TracingError',
    'TracingHandle',
    'TracingNotInstalledError',
    'attach_masking_exporter',
    'attach_masking_processor',
    'check_collector',
    'close_local_collector',
    'current_handle',
    'current_trace_id',
    'flush_tracing',
    'is_tracing_enabled',
    'launch_local_collector',
    'local_session_url',
    'mask_readable_span',
    'mask_span_in_place',
    'run_span_context',
    'setup_tracing',
    'shutdown_tracing',
    'suppressed_tracing',
    'trace_context',
]
