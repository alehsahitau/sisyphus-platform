"""Приватность инструментации Phoenix: auto-режим получает проектный TraceConfig."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from src.agent_core.agent_tracing import PhoenixTracingConfig, tracing as tracing_module
from src.agent_core.agent_tracing.tracing import _instrument, _register_provider

if TYPE_CHECKING:
    import pytest


class _RecordingInstrumentor:
    """Инструментатор, записывающий переданные параметры `instrument()`."""

    def __init__(self) -> None:
        self.is_instrumented_by_opentelemetry = False
        self.instrument_calls: list[dict[str, Any]] = []
        self.uninstrument_calls = 0

    def instrument(self, **kwargs: Any) -> None:
        """Запомнить tracer_provider/config и отметить инструментацию."""
        self.is_instrumented_by_opentelemetry = True
        self.instrument_calls.append(kwargs)

    def uninstrument(self) -> None:
        """Снять инструментацию."""
        self.is_instrumented_by_opentelemetry = False
        self.uninstrument_calls += 1


class _FakeProvider:
    """Минимальный провайдер для прямой проверки `_register_provider`."""


def _entry_points_with(**classes: type[Any]) -> Any:
    """Собрать fake `entry_points(group=...)` из классов инструментаторов."""

    def _load(group: str | None = None) -> list[SimpleNamespace]:
        assert group == 'openinference_instrumentor'
        return [SimpleNamespace(name=name, load=lambda cls=cls: cls) for name, cls in classes.items()]

    return _load


def test_auto_instrument_entry_points_receive_trace_config_and_respect_langchain_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Auto-режим инструментирует entry points с проектом TraceConfig и не трогает LangChain."""
    other_calls: list[dict[str, Any]] = []

    class FakeOtherInstrumentor:
        def __init__(self) -> None:
            self.is_instrumented_by_opentelemetry = False

        def instrument(self, **kwargs: Any) -> None:
            self.is_instrumented_by_opentelemetry = True
            other_calls.append(kwargs)

        def uninstrument(self) -> None:
            self.is_instrumented_by_opentelemetry = False

    class FakeLangChainInstrumentor:
        def instrument(self, **kwargs: Any) -> None:
            del kwargs
            raise AssertionError('LangChain не должен инструментироваться при instrument_langchain=False')

    monkeypatch.setattr(
        'importlib.metadata.entry_points',
        _entry_points_with(langchain=FakeLangChainInstrumentor, fake_other=FakeOtherInstrumentor),
    )
    monkeypatch.setattr(
        tracing_module,
        '_langchain_instrumentor',
        lambda: (_ for _ in ()).throw(AssertionError('явный LangChain-инструментатор не должен вызываться')),
    )
    config = PhoenixTracingConfig(
        auto_instrument=True,
        instrument_langchain=False,
        capture_content=False,
    )
    provider = object()

    names = _instrument(config, provider)

    assert len(other_calls) == 1
    assert other_calls[0]['tracer_provider'] is provider
    trace_config = other_calls[0]['config']
    assert trace_config.hide_inputs is True
    assert trace_config.hide_outputs is True
    assert trace_config.hide_input_messages is True
    assert trace_config.hide_output_messages is True
    assert 'langchain' not in names
    assert 'fake_other' in names


def test_auto_instrument_with_langchain_enabled_instruments_once_and_all_with_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При включённом LangChain explicit-инструментатор и auto-entry points получают TraceConfig."""
    explicit = _RecordingInstrumentor()
    other_calls: list[dict[str, Any]] = []

    class FakeOtherInstrumentor:
        def __init__(self) -> None:
            self.is_instrumented_by_opentelemetry = False

        def instrument(self, **kwargs: Any) -> None:
            self.is_instrumented_by_opentelemetry = True
            other_calls.append(kwargs)

        def uninstrument(self) -> None:
            self.is_instrumented_by_opentelemetry = False

    class FakeLangChainInstrumentor:
        def instrument(self, **kwargs: Any) -> None:
            del kwargs
            raise AssertionError('LangChain из auto-цикла не должен инструментироваться повторно')

    monkeypatch.setattr(
        'importlib.metadata.entry_points',
        _entry_points_with(langchain=FakeLangChainInstrumentor, fake_other=FakeOtherInstrumentor),
    )
    monkeypatch.setattr(tracing_module, '_langchain_instrumentor', lambda: explicit)
    provider = object()
    config = PhoenixTracingConfig(
        auto_instrument=True,
        instrument_langchain=True,
        capture_content=True,
    )

    names = _instrument(config, provider)

    assert len(explicit.instrument_calls) == 1
    assert explicit.instrument_calls[0]['tracer_provider'] is provider
    assert explicit.instrument_calls[0]['config'].hide_inputs is False
    assert len(other_calls) == 1
    assert other_calls[0]['config'].hide_inputs is False
    assert names.count('langchain') == 1
    assert 'fake_other' in names


def test_register_provider_owns_provider_and_never_sets_global(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ядро создаёт провайдер с проектным TraceConfig и не назначает глобальный."""
    from openinference.instrumentation import TracerProvider as OpenInferenceTracerProvider  # noqa: PLC0415 - проверка типа провайдера
    from opentelemetry import trace as trace_api  # noqa: PLC0415 - проверка глобального провайдера
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: PLC0415 - тестовый экспортёр

    global_before = trace_api.get_tracer_provider()
    monkeypatch.setattr(
        'src.infrastructure.observability.phoenix_backend.build_otlp_exporter',
        lambda descriptor, session=None: InMemorySpanExporter(),
    )
    config = PhoenixTracingConfig(
        auto_instrument=True,
        instrument_langchain=False,
        capture_content=False,
        mask_spans=False,
    )

    provider = _register_provider(config)
    try:
        assert isinstance(provider, OpenInferenceTracerProvider)
        assert trace_api.get_tracer_provider() is global_before
        trace_config = provider._oi_trace_config
        assert trace_config.hide_inputs is True
        assert trace_config.hide_outputs is True
        assert trace_config.hide_input_messages is True
        assert trace_config.hide_output_messages is True
    finally:
        provider.shutdown()
