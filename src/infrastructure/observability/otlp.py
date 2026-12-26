"""Общий OTLP-путь: HTTP/protobuf и gRPC exporter из нейтрального описания."""

from __future__ import annotations

import contextlib
import os
from typing import TYPE_CHECKING, Any

from src.agent_core.agent_tracing.errors import TracingNotInstalledError

if TYPE_CHECKING:
    from collections.abc import Generator

    from opentelemetry.sdk.trace.export import SpanExporter

    from src.agent_core.agent_tracing.policy import ExporterDescriptor

#: Стандартные OTLP-переменные, которые не должны подмешиваться в явные настройки.
_OTEL_EXPORTER_ENV_KEYS: tuple[str, ...] = (
    'OTEL_EXPORTER_OTLP_ENDPOINT',
    'OTEL_EXPORTER_OTLP_HEADERS',
    'OTEL_EXPORTER_OTLP_CERTIFICATE',
    'OTEL_EXPORTER_OTLP_TIMEOUT',
    'OTEL_EXPORTER_OTLP_COMPRESSION',
    'OTEL_EXPORTER_OTLP_TRACES_ENDPOINT',
    'OTEL_EXPORTER_OTLP_TRACES_HEADERS',
    'OTEL_EXPORTER_OTLP_TRACES_CERTIFICATE',
    'OTEL_EXPORTER_OTLP_TRACES_TIMEOUT',
    'OTEL_EXPORTER_OTLP_TRACES_COMPRESSION',
    'OTEL_EXPORTER_OTLP_INSECURE',
    'OTEL_EXPORTER_OTLP_TRACES_INSECURE',
)


@contextlib.contextmanager
def _scoped_env(updates: dict[str, str], *, clear: bool = False) -> Generator[None]:
    """Временно изменить/очистить OTLP env и восстановить прежние значения."""
    names = set(updates) | (set(_OTEL_EXPORTER_ENV_KEYS) if clear else set())
    previous = {name: os.environ.get(name) for name in names}
    if clear:
        for name in _OTEL_EXPORTER_ENV_KEYS:
            os.environ.pop(name, None)
    for name, value in updates.items():
        os.environ[name] = value
    try:
        yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def build_otlp_exporter(descriptor: ExporterDescriptor, *, session: Any = None) -> SpanExporter:
    """Создать OTLP exporter по нейтральному описанию.

    Args:
        descriptor: Endpoint, протокол, заголовки и CA-путь.
        session: Необязательная HTTP-сессия для тестового транспорта.

    Returns:
        Настроенный `SpanExporter`.

    Raises:
        ValueError: Неизвестный протокол.
    """
    headers = dict(descriptor.headers) or None
    if descriptor.protocol == 'http/protobuf':
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter  # noqa: PLC0415 - ленивый импорт
        except ImportError as exc:
            raise TracingNotInstalledError(
                'opentelemetry-exporter-otlp-proto-http', 'экспорта трейсов по HTTP'
            ) from exc

        scope = _scoped_env({}, clear=descriptor.isolate_env)
        with scope:
            return OTLPSpanExporter(
                endpoint=descriptor.endpoint,
                headers=headers,
                certificate_file=descriptor.certificate_path,
                timeout=descriptor.timeout_seconds,
                session=session,
            )
    if descriptor.protocol == 'grpc':
        try:
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter  # noqa: PLC0415 - ленивый импорт
        except ImportError as exc:
            raise TracingNotInstalledError(
                'opentelemetry-exporter-otlp-proto-grpc', 'экспорта трейсов по gRPC'
            ) from exc

        updates: dict[str, str] = {}
        if descriptor.certificate_path:
            updates['OTEL_EXPORTER_OTLP_TRACES_CERTIFICATE'] = descriptor.certificate_path
        scope = _scoped_env(updates, clear=descriptor.isolate_env)
        with scope:
            return OTLPSpanExporter(
                endpoint=descriptor.endpoint,
                headers=headers,
                insecure=descriptor.endpoint.startswith('http://'),
                timeout=descriptor.timeout_seconds,
            )
    raise ValueError(f'Неизвестный протокол OTLP: {descriptor.protocol!r}')


__all__ = ['build_otlp_exporter']
