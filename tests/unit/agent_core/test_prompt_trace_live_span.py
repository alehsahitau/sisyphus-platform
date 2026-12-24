"""Prompt trace: версия/имя шаблона в live-спане и контексте модели, без PII."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from langchain_core.messages import AIMessage
from openinference.semconv.trace import SpanAttributes
from opentelemetry import context as otel_context
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from src.agent_core.agents.factory import AgentHandle, build_agent
from src.agent_core.agents.settings import AgentSpec
from src.agent_core.prompts import (
    PromptTemplateSpec,
    load_system_template,
    prompt_trace_context,
    resolve_system_template,
)
from src.agent_core.registry.specs import ASSISTANT_SPEC
from tests.unit.agent_core._fakes import ToolSupportingFakeModel

if TYPE_CHECKING:
    import pytest


def _provider() -> tuple[TracerProvider, InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def test_prompt_trace_context_sets_span_and_otel_context_without_raw_variables() -> None:
    """Контекст шаблона несёт имя/версию, а пользовательские переменные скрываются."""
    provider, exporter = _provider()
    tracer = provider.get_tracer('test.prompt')
    spec = PromptTemplateSpec(name='assistant', version='1.2.3', template='Ты агент. {secret}')

    with (
        tracer.start_as_current_span('llm.chat'),
        prompt_trace_context(spec, variables={'secret': 'секретные данные'}, capture_content=False),
    ):
        assert otel_context.get_value(SpanAttributes.LLM_PROMPT_TEMPLATE_VERSION) == '1.2.3'
        variables = otel_context.get_value(SpanAttributes.LLM_PROMPT_TEMPLATE_VARIABLES)
        assert 'секретные данные' not in str(variables)
        assert '<REDACTED>' in str(variables)

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    attributes = dict(spans[0].attributes or {})
    assert attributes['prompt.name'] == 'assistant'
    assert attributes['prompt.version'] == '1.2.3'
    assert 'секретные данные' not in str(attributes)


def test_resolve_system_template_matches_product_spec_body() -> None:
    """Тело системного промпта продукта сопоставляется с md-шаблоном и версией."""
    template = resolve_system_template(ASSISTANT_SPEC.system_prompt)

    assert template is not None
    assert template.name == 'assistant'
    assert template.version == load_system_template('assistant').version


async def test_build_agent_attaches_resolved_prompt_template(monkeypatch: pytest.MonkeyPatch) -> None:
    """Собранный `AgentHandle` несёт шаблон с версией для live-спана."""
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))

    def _fake_chat_model(*_args: Any, **_kwargs: Any) -> ToolSupportingFakeModel:
        return ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))

    monkeypatch.setattr('src.agent_core.agents.factory.get_chat_model', _fake_chat_model)

    handle = await build_agent(ASSISTANT_SPEC, model=model, tracing=False)

    assert handle.prompt_template is not None
    assert handle.prompt_template.name == 'assistant'
    assert handle.prompt_template.version == load_system_template('assistant').version


async def test_agent_handle_ainvoke_writes_prompt_version_to_live_span() -> None:
    """Вызов агента применяет `prompt_trace_context` к активному спану."""

    class _Graph:
        async def ainvoke(self, _state: Any, *, config: Any = None, **kwargs: Any) -> dict[str, Any]:
            del config, kwargs
            return {'messages': [AIMessage(content='ответ')]}

    provider, exporter = _provider()
    tracer = provider.get_tracer('test.agent')
    spec = PromptTemplateSpec(name='support_assistant', version='2.0.0', template='Ты поддержка.')
    handle = AgentHandle(
        name='support_assistant',
        graph=cast('Any', _Graph()),
        provider='test',
        model_name='test',
        prompt_template=spec,
    )

    with tracer.start_as_current_span('run.execute'):
        await handle.ainvoke('привет', session_id='conv-1', user_id='usr-1')

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    attributes = dict(spans[0].attributes or {})
    assert attributes['prompt.name'] == 'support_assistant'
    assert attributes['prompt.version'] == '2.0.0'


def test_prompt_trace_context_hides_raw_template_when_capture_content_disabled() -> None:
    """При `capture_content=False` сырой текст шаблона не попадает в атрибуты спана."""
    from openinference.instrumentation import OITracer, TraceConfig  # noqa: PLC0415 - проверка OpenInference

    provider, exporter = _provider()
    tracer = OITracer(provider.get_tracer('test.prompt.template'), TraceConfig())
    body = 'SECRET_TEMPLATE_BODY: {secret}'
    spec = PromptTemplateSpec(name='support_assistant', version='3.0.0', template=body)

    with (
        tracer.start_as_current_span('outer'),
        prompt_trace_context(spec, variables={'secret': 'secret-value'}, capture_content=False),
        tracer.start_as_current_span('llm.chat'),
    ):
        pass

    spans = exporter.get_finished_spans()
    serialized = str([dict(span.attributes or {}) for span in spans])
    assert 'SECRET_TEMPLATE_BODY' not in serialized
    assert 'secret-value' not in serialized
    inner = dict(next(span for span in spans if span.name == 'llm.chat').attributes or {})
    assert inner[SpanAttributes.LLM_PROMPT_TEMPLATE] == '<REDACTED>'
    assert inner[SpanAttributes.LLM_PROMPT_TEMPLATE_VERSION] == '3.0.0'
    outer = dict(next(span for span in spans if span.name == 'outer').attributes or {})
    assert outer['prompt.name'] == 'support_assistant'
    assert outer['prompt.version'] == '3.0.0'


def test_prompt_trace_context_keeps_raw_template_when_capture_content_enabled() -> None:
    """При `capture_content=True` шаблон и переменные передаются в спан как есть."""
    from openinference.instrumentation import OITracer, TraceConfig  # noqa: PLC0415 - проверка OpenInference

    provider, exporter = _provider()
    tracer = OITracer(provider.get_tracer('test.prompt.template'), TraceConfig())
    body = 'Ты агент поддержки. {secret}'
    spec = PromptTemplateSpec(name='support_assistant', version='3.0.0', template=body)

    with (
        tracer.start_as_current_span('outer'),
        prompt_trace_context(spec, variables={'secret': 'payload'}, capture_content=True),
        tracer.start_as_current_span('llm.chat'),
    ):
        pass

    inner = dict(next(span for span in exporter.get_finished_spans() if span.name == 'llm.chat').attributes or {})
    assert inner[SpanAttributes.LLM_PROMPT_TEMPLATE] == body
    assert 'payload' in str(inner[SpanAttributes.LLM_PROMPT_TEMPLATE_VARIABLES])


async def test_custom_spec_without_md_template_gets_unversioned_prompt() -> None:
    """Синтетическая спека не падает без md-шаблона и помечается `unversioned`."""
    spec = AgentSpec(
        name='synthetic_agent',
        system_prompt='Синтетический системный промпт.',
    )
    model = ToolSupportingFakeModel(messages=iter([AIMessage(content='ok')]))

    handle = await build_agent(spec, model=model, tracing=False)

    assert handle.prompt_template is not None
    assert handle.prompt_template.name == 'synthetic_agent'
    assert handle.prompt_template.version == 'unversioned'
