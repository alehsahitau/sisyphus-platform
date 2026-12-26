"""SPI backend-адаптеров наблюдаемости и общие типы результатов."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, runtime_checkable

from src.agent_core.agent_tracing.policy import (
    ExporterDescriptor,
    ExporterPlan,
    SpanMapper,
    TracingPolicy,
)

if TYPE_CHECKING:
    from src.agent_core.agent_tracing.collector import CollectorHealth


@dataclass(frozen=True, slots=True)
class BackendCapabilities:
    """Декларация поддерживаемых возможностей backend'а.

    Attributes:
        spans: Принимает ли backend OTLP-спаны.
        feedback: Поддерживает ли backend отправку оценок ответов.
        feedback_reason: Причина отключённой feedback-возможности.
        trace_lookup: Есть ли у backend lookup по trace_id.
        metrics: Поддерживаются ли метрики.
        logs: Поддерживаются ли логи.
    """

    spans: bool = True
    feedback: bool = False
    feedback_reason: str | None = None
    trace_lookup: bool = False
    metrics: bool = False
    logs: bool = False


@runtime_checkable
class ObservabilityBackend(Protocol):
    """Контракт backend-адаптера наблюдаемости.

    Ядро трейсинга не знает конкретных SDK: адаптер описывает exporter,
    опционально проверяет коллектор, готовит exporter + semantic mapping,
    освобождает ресурсы и предоставляет feedback sink, если он поддержан.
    """

    @property
    def id(self) -> str:
        """Стабильный идентификатор backend'а."""
        ...

    @property
    def display_name(self) -> str:
        """Человекочитаемое имя для логов."""
        ...

    @property
    def capabilities(self) -> BackendCapabilities:
        """Декларация возможностей backend'а."""
        ...

    def describe_exporter(self, policy: TracingPolicy) -> ExporterDescriptor:
        """Описать endpoint, протокол, заголовки и ресурс exporter'а."""
        ...

    async def probe(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> CollectorHealth | None:
        """Опциональная проверка доступности коллектора."""
        ...

    def prepare_exporter(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> ExporterPlan:
        """Создать exporter и необязательный semantic mapping."""
        ...

    def semantic_mapping(self) -> SpanMapper | None:
        """Вернуть semantic mapping спанов (выполняется до маскирования)."""
        ...

    async def close(self) -> None:
        """Освободить ресурсы адаптера."""
        ...

    def feedback_sink(self, *, config: Any | None = None) -> Any | None:
        """Вернуть feedback sink либо `None`, если возможность не активна."""
        ...


def extract_section(config: Any, section_name: str) -> tuple[Any | None, Any]:
    """Вернуть `(общий конфиг, секция backend'а)` из нейтрального или секционного конфига."""
    if config is None:
        from src.infrastructure.observability.config_resolution import resolve_observability_config  # noqa: PLC0415 - ленивый импорт

        config = resolve_observability_config()
    if hasattr(config, section_name):
        return config, getattr(config, section_name)
    return None, config


class BaseObservabilityBackend:
    """Базовые реализации необязательных частей SPI для адаптеров."""

    id: ClassVar[str] = ''
    display_name: ClassVar[str] = ''

    def __init__(self, config: Any | None = None) -> None:
        """Запомнить конфигурацию адаптера."""
        self._raw_config = config

    def semantic_mapping(self) -> SpanMapper | None:
        """По умолчанию adapter semantic mapping не нужен."""
        return None

    async def probe(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> CollectorHealth | None:
        """По умолчанию backend не имеет отдельного health-probe."""
        del policy, descriptor
        return None

    def prepare_exporter(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> ExporterPlan:
        """Создать exporter; обязателен для конкретного адаптера."""
        raise NotImplementedError

    def build_exporter(self, policy: TracingPolicy, descriptor: ExporterDescriptor) -> ExporterPlan:
        """Совместимый alias `prepare_exporter`."""
        return self.prepare_exporter(policy, descriptor)

    async def close(self) -> None:
        """По умолчанию освобождать нечего."""
        return

    def feedback_sink(self, *, config: Any | None = None) -> Any | None:
        """По умолчанию feedback sink отсутствует."""
        del config
        return None

    def autostart_hint(self, policy: TracingPolicy) -> str | None:
        """Подсказка при недоступном коллекторе."""
        del policy
        return None


__all__ = [
    'BackendCapabilities',
    'BaseObservabilityBackend',
    'ExporterDescriptor',
    'ExporterPlan',
    'ObservabilityBackend',
    'SpanMapper',
    'TracingPolicy',
    'extract_section',
]
