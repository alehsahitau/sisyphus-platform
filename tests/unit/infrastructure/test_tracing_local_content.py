"""Локальный dev-профиль Phoenix сохраняет промпты и PII в OTLP-спанах."""

from __future__ import annotations

from unittest.mock import patch

from langchain_core.messages import AIMessage

from src.agent_core.agent_tracing.settings import PhoenixTracingConfig
from src.agent_core.agent_tracing.tracing import _trace_config
from src.agent_core.agents import AgentCapabilities, AgentSpec, build_agent
from tests.unit.infrastructure._observability_helpers import _FakeModel


async def test_local_profile_spans_contain_prompt_output_and_pii() -> None:
    """В локальной разработке OTLP-спан содержит prompt/output, email, телефон и ключ."""
    from openinference.instrumentation.langchain import LangChainInstrumentor  # noqa: PLC0415 - опциональная зависимость
    from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415 - опциональная зависимость
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: PLC0415 - опциональная зависимость
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: PLC0415 - опциональная зависимость

    config = PhoenixTracingConfig(capture_content=True, mask_spans=False)
    assert config.capture_content is True
    assert config.mask_spans is False
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    instr = LangChainInstrumentor()
    if instr.is_instrumented_by_opentelemetry:
        instr.uninstrument()
    instr.instrument(tracer_provider=provider, config=_trace_config(config))
    prompt = 'Проверь отчёт ivan@example.com, телефон +7 999 123-45-67, ключ sk-1234567890abcdef1234567890abcdef'
    reply = 'Готово для ivan@example.com: ivan@example.com / +7 999 123-45-67 / sk-1234567890abcdef1234567890abcdef'
    model = _FakeModel(messages=iter([AIMessage(content=reply)]))
    spec = AgentSpec(
        name='local_pii_probe',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(todo_list=False, filesystem_mode='none'),
    )
    try:
        with patch('src.agent_core.agents.factory.get_chat_model', return_value=model):
            handle = await build_agent(spec, model=model, tracing=False)
            await handle.ainvoke(prompt, session_id='sess-local', user_id='user-local', thread_id='thr-local')
    finally:
        instr.uninstrument()

    spans = exporter.get_finished_spans()
    assert spans
    serialized = str([dict(span.attributes or {}) for span in spans])
    assert 'ivan@example.com' in serialized
    assert '+7 999 123-45-67' in serialized
    assert 'sk-1234567890abcdef1234567890abcdef' in serialized
    assert 'Проверь отчёт' in serialized
    assert 'Готово для' in serialized
