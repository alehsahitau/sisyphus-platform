"""Тесты логирования/наблюдаемости (часть старого монолита)."""

from __future__ import annotations

import json
import logging
from typing import Any
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage

from src.agent_core.agent_tracing import (
    CollectorUnavailableError,
    PhoenixTracingConfig,
    TracingNotInstalledError,
    attach_masking_exporter,
    mask_readable_span,
    setup_tracing,
    shutdown_tracing,
)
from src.agent_core.agent_tracing.collector import check_collector
from src.agent_core.agents import (
    AgentCapabilities,
    AgentSpec,
    SubAgentSpec,
    build_agent,
)
from src.infrastructure.config import Environment
from src.infrastructure.logging import (
    clear_log_context,
    get_logger,
)
from tests.unit.infrastructure._observability_helpers import (
    _capture_json_logs,
    _FakeModel,
    _parse_json_lines,
)


def test_masking_exporter_scrubs_pii_in_phoenix_spans() -> None:
    """Проверить, что `MaskingSpanExporter` маскирует секреты и PII в атрибутах спанов OTel/Phoenix."""
    from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    attach_masking_exporter(provider)
    # Повторное подключение идемпотентно:
    attach_masking_exporter(provider)

    tracer = provider.get_tracer('test.phoenix.privacy')
    with tracer.start_as_current_span('llm.completion') as span:
        span.set_attribute(
            'input.value', 'Документ пользователя ivan@example.com, ключ sk-1234567890abcdef1234567890abcdef'
        )
        span.set_attribute('llm.prompts', ['Телефон +7 999 111-22-33', 'Обычный текст'])
        span.set_attribute('llm.token_count.total', 128)

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    attrs = dict(spans[0].attributes or {})
    assert attrs['input.value'] == 'Документ пользователя <EMAIL>, ключ <API_KEY>'
    prompts_attr = attrs['llm.prompts']
    assert isinstance(prompts_attr, (list, tuple))
    assert list(prompts_attr) == ['Телефон <PHONE>', 'Обычный текст']
    assert attrs['llm.token_count.total'] == 128


def test_local_tracing_captures_content_for_debugging() -> None:
    """Локальный профиль пишет промпты и ответы в спаны: иначе Phoenix слепой."""
    from src.agent_core.agent_tracing import PhoenixTracingConfig  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    assert PhoenixTracingConfig.load().capture_content is True


def test_phoenix_tracing_config_prod_mask_spans_invariant() -> None:
    """В production отключение `mask_spans` запрещено инвариантом `PhoenixTracingConfig`."""
    with pytest.raises(ValueError, match='mask_spans=False запрещён в production'):
        PhoenixTracingConfig(
            app_env=Environment.PROD,
            collector_endpoint='https://phoenix.internal.example.com',
            batch=True,
            autostart=False,
            mask_spans=False,
        )


def test_phoenix_tracing_config_prod_capture_content_invariant() -> None:
    """В production `capture_content=True` запрещён: промпты и пользовательские данные уедут в спаны."""
    with pytest.raises(ValueError, match='capture_content=True запрещён в production'):
        PhoenixTracingConfig(
            app_env=Environment.PROD,
            collector_endpoint='https://phoenix.internal.example.com',
            batch=True,
            autostart=False,
            mask_spans=True,
            capture_content=True,
        )


async def test_setup_tracing_logs_fatal_when_required_collector_unavailable() -> None:
    """При `required=True` недоступный коллектор или отсутствующий пакет логируется на уровне `FATAL`."""
    await shutdown_tracing()
    buf, _ = _capture_json_logs()

    cfg = PhoenixTracingConfig(
        enabled=True,
        collector_endpoint='http://127.0.0.1:59999',
        probe=True,
        probe_timeout=0.2,
        autostart=False,
        required=True,
    )
    with pytest.raises(CollectorUnavailableError):
        await setup_tracing(cfg, force=True)

    records = _parse_json_lines(buf)
    fatal_records = [r for r in records if r['level'] == 'FATAL']
    assert len(fatal_records) == 1
    assert 'обязательный коллектор Phoenix недоступен' in fatal_records[0]['message']

    # Проверяем случай отсутствующего пакета при required=True:
    buf2, _ = _capture_json_logs()
    cfg_no_probe = PhoenixTracingConfig(
        enabled=True,
        collector_endpoint='http://127.0.0.1:59999',
        probe=False,
        required=True,
    )
    with (
        patch(
            'src.agent_core.agent_tracing.tracing._register_provider',
            side_effect=TracingNotInstalledError('arize-phoenix-otel', 'тест'),
        ),
        pytest.raises(TracingNotInstalledError),
    ):
        await setup_tracing(cfg_no_probe, force=True)

    records2 = _parse_json_lines(buf2)
    assert any(r['level'] == 'FATAL' and 'пакеты трейсинга не установлены' in r['message'] for r in records2)


def test_masking_exporter_scrubs_events_and_error_status() -> None:
    """Проверить маскирование `events` (`record_exception`) и `status.description` в аварийных спанах."""
    from opentelemetry import trace as trace_api  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    attach_masking_exporter(provider)

    tracer = provider.get_tracer('test.phoenix.error')
    with tracer.start_as_current_span('failing_span') as err_span:
        err_span.record_exception(RuntimeError('Leaked key sk-1234567890abcdef1234567890abcdef'))
        err_span.set_status(
            trace_api.Status(
                trace_api.StatusCode.ERROR,
                'Failed for ivan@example.com with sk-1234567890abcdef1234567890abcdef',
            )
        )

    fail_sp = exporter.get_finished_spans()[0]
    assert '<API_KEY>' in (fail_sp.status.description or '')
    assert 'sk-1234567890abcdef' not in (fail_sp.status.description or '')
    ev_attrs = dict(fail_sp.events[0].attributes or {})
    assert '<API_KEY>' in str(ev_attrs.get('exception.message', ''))


async def test_phoenix_end_to_end_trace_tree_subagents_and_masking() -> None:
    """Проверить целостность дерева спанов Phoenix (parent -> tool -> subagent), сохранение `session_id` и маскирование."""
    from langchain_core.tools import StructuredTool  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from openinference.instrumentation.langchain import LangChainInstrumentor  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    clear_log_context()
    buf, _ = _capture_json_logs()
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    attach_masking_exporter(provider)

    instr = LangChainInstrumentor()
    if instr.is_instrumented_by_opentelemetry:
        instr.uninstrument()
    instr.instrument(tracer_provider=provider)
    tool_log = get_logger('test.phoenix.tool')

    def search_document(email: str) -> str:
        tool_log.info('вызов инструмента поиска документа', extra={'user_email': email})
        return f'Document for {email}, phone +7 999 123-45-67'

    document_tool = StructuredTool.from_function(
        func=search_document, name='search_document', description='Search document'
    )
    sub_spec = SubAgentSpec(name='reviewer', description='Review document', system_prompt='Ты ревьюер.')
    spec = AgentSpec(
        name='assistant',
        system_prompt='Ты тестовый ассистент.',
        tools=(document_tool,),
        capabilities=AgentCapabilities(subagents=(sub_spec,), subagent_mode='tools'),
    )
    main_model = _FakeModel(
        messages=iter(
            [
                AIMessage(
                    content='',
                    tool_calls=[{'name': 'search_document', 'args': {'email': 'ivan@example.com'}, 'id': 'tc1'}],
                ),
                AIMessage(
                    content='',
                    tool_calls=[{'name': 'task_reviewer', 'args': {'task': 'Проверь ivan@example.com'}, 'id': 'tc2'}],
                ),
                AIMessage(content='Готово для ivan@example.com'),
            ]
        )
    )

    try:
        with patch(
            'src.agent_core.agents.factory.get_chat_model',
            return_value=_FakeModel(messages=iter([AIMessage(content='Ревью для ivan@example.com завершено')])),
        ):
            handle = await build_agent(spec, model=main_model, tracing=False)
            await handle.ainvoke(
                'Проверь ivan@example.com с ключом sk-1234567890abcdef1234567890abcdef',
                session_id='sess-777',
                user_id='user-99',
                thread_id='thr-777',
            )
    finally:
        instr.uninstrument()
        logging.getLogger('sisyphus').setLevel(logging.INFO)

    spans = exporter.get_finished_spans()
    trace_ids = {f'{s.context.trace_id:032x}' for s in spans if s.context is not None}
    assert len(trace_ids) == 1

    sub_attrs: dict[str, Any] = dict(next(s for s in spans if s.name == 'subagent:reviewer').attributes or {})
    assert sub_attrs.get('session.id') == 'sess-777'
    # user.id псевдонимизируется: открытый идентификатор в спаны не уходит.
    assert str(sub_attrs.get('user.id')).startswith('sha256:')
    assert set(sub_attrs.get('tag.tags') or ()) >= {'assistant', 'subagent', 'reviewer'}
    sub_meta = json.loads(str(sub_attrs.get('metadata') or '{}'))
    assert (sub_meta.get('session_id'), sub_meta.get('thread_id'), sub_meta.get('parent_agent')) == (
        'sess-777',
        'thr-777',
        'assistant',
    )

    all_attrs_json = json.dumps([dict(sp.attributes or {}) for sp in spans], ensure_ascii=False)
    assert all(leak not in all_attrs_json for leak in ('ivan@example.com', 'sk-1234567890abcdef', '+7 999 123-45-67'))

    tool_rec = next(r for r in _parse_json_lines(buf) if r['message'] == 'вызов инструмента поиска документа')
    assert (tool_rec.get('trace_id'), tool_rec.get('session_id'), tool_rec.get('user_email')) == (
        next(iter(trace_ids)),
        'sess-777',
        '<EMAIL>',
    )
    assert len(str(tool_rec.get('span_id', ''))) == 16


def test_masking_is_fail_closed_for_span_attributes() -> None:
    """Если маскирование упало, атрибуты копии спана вычищаются, а не уходят как есть."""
    from unittest.mock import patch  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    from opentelemetry.sdk.trace import ReadableSpan  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from opentelemetry.trace import INVALID_SPAN_CONTEXT  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

    span = ReadableSpan(
        name='x',
        context=INVALID_SPAN_CONTEXT,
        attributes={'input.value': 'секрет sk-1234567890abcdef1234567890abcdef', 'session.id': 'sess-1'},
        start_time=0,
        end_time=1,
    )

    with patch('src.agent_core.agent_tracing.masking._mask_single_attr_value', side_effect=RuntimeError('boom')):
        masked = mask_readable_span(span)

    attrs = dict(masked.attributes or {})
    assert attrs['input.value'] == '<MASKING_FAILED>'
    assert attrs['session.id'] == 'sess-1'


def test_local_tracing_does_not_mask_span_attributes() -> None:
    """Локальный профиль не маскирует атрибуты спанов: иначе отладка слепая."""
    from src.agent_core.agent_tracing import PhoenixTracingConfig  # noqa: PLC0415 - ленивый импорт

    config = PhoenixTracingConfig.load()

    assert config.mask_spans is False
    assert config.capture_content is True


def test_prod_profile_restores_masking_and_capture_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production-профиль возвращает маскирование и не пишет контент в спаны."""
    from src.agent_core.agent_tracing import PhoenixTracingConfig  # noqa: PLC0415 - ленивый импорт
    from src.infrastructure.config import clear_config_cache  # noqa: PLC0415 - ленивый импорт

    monkeypatch.setenv('APP_ENV', 'prod')
    monkeypatch.setenv('PHOENIX_COLLECTOR_ENDPOINT', 'https://phoenix.internal.example.com')
    clear_config_cache()
    try:
        config = PhoenixTracingConfig.load()
    finally:
        clear_config_cache()

    assert config.mask_spans is True
    assert config.capture_content is False


async def test_collector_probe_degrades_on_missing_ca(tmp_path: Any) -> None:
    """Битый путь CA не роняет процесс при required=false."""

    config = PhoenixTracingConfig(
        collector_endpoint='https://localhost:6006',
        ca_certificate=str(tmp_path / 'missing.pem'),
        enabled=True,
    )

    health = await check_collector(config)

    assert health.available is False
    assert health.detail is not None
    assert 'Error' in health.detail


async def test_setup_tracing_required_false_returns_disabled_handle_on_missing_collector() -> None:
    """UI при `required=false` стартует с выключенным трейсингом, если коллектор недоступен."""
    await shutdown_tracing()
    config = PhoenixTracingConfig(
        enabled=True,
        collector_endpoint='http://127.0.0.1:59998',
        probe=True,
        probe_timeout=0.2,
        autostart=False,
        required=False,
    )

    try:
        handle = await setup_tracing(config, force=True)
        assert handle.enabled is False
        assert handle.reason
    finally:
        await shutdown_tracing()
