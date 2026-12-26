"""Внешняя наблюдаемость: SPI backend'ов, OTLP, feedback-адаптеры и реестр.

Пакет не импортирует vendor SDK при загрузке: конкретный адаптер подтягивается
лениво через `get_backend` или атрибут модуля.
"""

from __future__ import annotations

from typing import Any

from src.agent_core.agent_tracing.policy import (
    ExporterDescriptor,
    ExporterPlan,
    TracingPolicy,
)
from src.agent_core.agent_tracing.tracing import set_default_backend_resolver
from src.infrastructure.observability.config_resolution import (
    neutral_env_present,
    observability_config_from_legacy_phoenix,
    resolve_observability_config,
    resolve_observability_config_from_mapping,
)
from src.infrastructure.observability.feedback import build_feedback_annotation_binding
from src.infrastructure.observability.phoenix_annotations import (
    ANNOTATION_TIMEOUT_SEC,
    PhoenixFeedbackAnnotator,
    RepositoryRunTraceLookup,
    build_feedback_annotation_adapters,
)
from src.infrastructure.observability.registry import (
    available_backends,
    create_backend,
    get_backend,
    get_observability_backend,
)
from src.infrastructure.observability.spi import (
    BackendCapabilities,
    BaseObservabilityBackend,
    ObservabilityBackend,
)

_LAZY_ATTRS: dict[str, tuple[str, str]] = {
    'PhoenixBackend': ('src.infrastructure.observability.phoenix_backend', 'PhoenixBackend'),
    'PhoenixObservabilityBackend': ('src.infrastructure.observability.phoenix_backend', 'PhoenixObservabilityBackend'),
    'LangfuseBackend': ('src.infrastructure.observability.langfuse_backend', 'LangfuseBackend'),
    'LangfuseObservabilityBackend': (
        'src.infrastructure.observability.langfuse_backend',
        'LangfuseObservabilityBackend',
    ),
    'LangfuseFeedbackSink': ('src.infrastructure.observability.langfuse_feedback', 'LangfuseFeedbackSink'),
    'MLflowBackend': ('src.infrastructure.observability.mlflow_backend', 'MLflowBackend'),
    'MLflowObservabilityBackend': ('src.infrastructure.observability.mlflow_backend', 'MLflowObservabilityBackend'),
    'OpikBackend': ('src.infrastructure.observability.opik_backend', 'OpikBackend'),
    'OpikObservabilityBackend': ('src.infrastructure.observability.opik_backend', 'OpikObservabilityBackend'),
    'build_otlp_exporter': ('src.infrastructure.observability.otlp', 'build_otlp_exporter'),
}


def _resolve_default_backend(policy: TracingPolicy) -> Any:
    """Подобрать адаптер для политики без явного backend-объекта.

    Использует тот же resolver, что и composition root: без `OBSERVABILITY_*`
    legacy `PHOENIX_*` переводятся в Phoenix-секцию, а явный neutral-конфиг
    всегда сильнее.
    """
    config = resolve_observability_config()
    backend_id = policy.backend or config.backend
    return get_backend(backend_id, config=config)


set_default_backend_resolver(_resolve_default_backend)


def __getattr__(name: str) -> Any:
    """Лениво импортировать конкретный адаптер по имени атрибута пакета."""
    target = _LAZY_ATTRS.get(name)
    if target is None:
        raise AttributeError(f'module {__name__!r} has no attribute {name!r}')
    from importlib import import_module  # noqa: PLC0415 - ленивый импорт

    module = import_module(target[0])
    value = getattr(module, target[1])
    globals()[name] = value
    return value


__all__ = [
    'ANNOTATION_TIMEOUT_SEC',
    'BackendCapabilities',
    'BaseObservabilityBackend',
    'ExporterDescriptor',
    'ExporterPlan',
    'LangfuseBackend',
    'LangfuseFeedbackSink',
    'MLflowBackend',
    'ObservabilityBackend',
    'OpikBackend',
    'PhoenixBackend',
    'PhoenixFeedbackAnnotator',
    'RepositoryRunTraceLookup',
    'TracingPolicy',
    'available_backends',
    'build_feedback_annotation_adapters',
    'build_feedback_annotation_binding',
    'build_otlp_exporter',
    'create_backend',
    'get_backend',
    'get_observability_backend',
    'neutral_env_present',
    'observability_config_from_legacy_phoenix',
    'resolve_observability_config',
    'resolve_observability_config_from_mapping',
]
