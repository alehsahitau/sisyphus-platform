"""Совместимый мост глобального OTel-провайдера к активному handle'у слоя.

Владелец провайдера — только слой трейсинга: глобальный OTel API получает
делегирующий мост, чтобы потребители `opentelemetry.trace.get_tracer` видели
активный провайдер и не становились вторыми владельцами.
"""

from __future__ import annotations

from typing import Any, cast

from src.infrastructure.logging import get_logger

_log = get_logger(__name__)


class _GlobalProviderBridge:
    """Мост, делегирующий `get_tracer`/flush текущему провайдеру слоя."""

    __slots__ = ('_target',)

    def __init__(self) -> None:
        """Создать мост без активного провайдера."""
        self._target: Any = None

    def bind(self, provider: Any) -> None:
        """Переключить мост на новый провайдер (или `None` при остановке)."""
        self._target = provider

    def get_tracer(self, name: str, *args: Any, **kwargs: Any) -> Any:
        """Вернуть tracer активного провайдера либо no-op tracer."""
        target = self._target
        if target is None:
            from opentelemetry import trace as trace_api  # noqa: PLC0415 - опциональная зависимость

            return trace_api.NoOpTracerProvider().get_tracer(name, *args, **kwargs)
        try:
            return target.get_tracer(name, *args, **kwargs)
        except TypeError as exc:
            _log.debug('провайдер не принял расширенные аргументы get_tracer', extra={'error_type': type(exc).__name__})
            return target.get_tracer(name)

    def add_span_processor(self, processor: Any) -> None:
        """Делегировать добавление процессора активному провайдеру, если он это умеет."""
        target = self._target
        if target is not None:
            method = getattr(target, 'add_span_processor', None)
            if callable(method):
                method(processor)

    def shutdown(self) -> None:
        """Не завершать провайдер через глобальный мост: им владеет слой трейсинга."""
        return

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        """Делегировать flush активному провайдеру либо вернуть успех для no-op."""
        target = self._target
        if target is None:
            return True
        method = getattr(target, 'force_flush', None)
        if callable(method):
            return bool(method(timeout_millis))
        return True


_GLOBAL_BRIDGE = _GlobalProviderBridge()


def bind_global_provider(provider: Any) -> None:
    """Привязать совместимый глобальный мост к активному провайдеру слоя."""
    try:
        from opentelemetry import trace as trace_api  # noqa: PLC0415 - опциональная зависимость

        current = trace_api.get_tracer_provider()
        if current is _GLOBAL_BRIDGE:
            _GLOBAL_BRIDGE.bind(provider)
            return
        if isinstance(current, trace_api.ProxyTracerProvider):
            trace_api.set_tracer_provider(cast('Any', _GLOBAL_BRIDGE))
            _GLOBAL_BRIDGE.bind(provider)
            return
        _log.debug('глобальный OTel-провайдер занят внешним кодом: мост не установлен')
    except Exception as exc:  # noqa: BLE001 - совместимый мост не должен ломать инициализацию
        _log.debug('глобальный мост трейсинга не установлен', extra={'error_type': type(exc).__name__})


def clear_global_provider() -> None:
    """Снять привязку моста при остановке трейсинга."""
    _GLOBAL_BRIDGE.bind(None)


__all__ = ['bind_global_provider', 'clear_global_provider']
