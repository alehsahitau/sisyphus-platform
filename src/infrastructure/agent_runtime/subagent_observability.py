"""OTel-адаптер наблюдаемости фоновых задач саб-агентов.

Использует общий провайдер трейсинга процесса (экспортёр уже настроен
`setup_observability`): второй exporter не создаётся. Выключенный трейсинг
даёт no-op спан. В атрибуты попадают только примитивы из прикладного слоя;
тексты инструкций и результатов туда не передаются по контракту порта.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from opentelemetry import trace

if TYPE_CHECKING:
    from collections.abc import Generator, Mapping

__all__ = ['OpenTelemetrySubagentTelemetry']

_TRACER_NAME = 'sisyphus.subagent_tasks'
#: Типы, которые OTel принимает как атрибуты спана без приведения.
_SCALARS = (str, bool, int, float)


class _SpanHandle:
    """Адаптер активного OTel-спана к порту наблюдаемости."""

    def __init__(self, span: Any) -> None:
        self._span = span

    def set_attribute(self, key: str, value: object) -> None:
        """Записать скалярный атрибут; `None` и объекты игнорируются."""
        if isinstance(value, _SCALARS):
            self._span.set_attribute(key, value)


class OpenTelemetrySubagentTelemetry:
    """Создаёт спаны `subagent_task.*` в текущем OTel-контексте."""

    @contextmanager
    def span(
        self,
        name: str,
        attributes: Mapping[str, object] | None = None,
    ) -> Generator[_SpanHandle | None]:
        """Открыть спан с безопасными атрибутами и передать ручку операции."""
        tracer = trace.get_tracer(_TRACER_NAME)
        with tracer.start_as_current_span(name) as span:
            handle = _SpanHandle(span)
            for key, value in (attributes or {}).items():
                handle.set_attribute(key, value)
            yield handle
