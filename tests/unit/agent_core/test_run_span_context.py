"""Родительский спан запуска привязывает корреляционные поля к логам."""

from __future__ import annotations

from src.agent_core.agent_tracing import current_trace_id, run_span_context
from src.infrastructure.logging import clear_log_context, current_log_context


def test_run_span_context_binds_run_fields() -> None:
    """Поля run/conversation/worker/attempt доступны логгеру внутри блока."""
    clear_log_context()

    with run_span_context(
        session_id='conv-1',
        user_id='usr-1',
        metadata={
            'run_id': 'run-1',
            'conversation_id': 'conv-1',
            'worker_id': 'worker-1',
            'attempt': 2,
            'phase': 'execute',
        },
        tags=['run', 'execute'],
    ):
        context = current_log_context()
        assert context['session_id'] == 'conv-1'
        assert context['user_id'] == 'usr-1'
        assert context['run_id'] == 'run-1'
        assert context['conversation_id'] == 'conv-1'
        assert context['worker_id'] == 'worker-1'
        assert context['attempt'] == 2

    assert 'run_id' not in current_log_context()


def test_current_trace_id_returns_active_span_trace_id() -> None:
    """Внутри активного OTel-спана helper отдаёт 32-hex trace id."""
    from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415 - тяжёлый импорт OTel

    tracer = TracerProvider().get_tracer('test.current_trace_id')
    with tracer.start_as_current_span('active') as span:
        trace_id = current_trace_id()
        expected = f'{span.get_span_context().trace_id:032x}'
        assert trace_id == expected
        assert len(trace_id) == 32
        int(trace_id, 16)

    assert current_trace_id() is None


def test_current_trace_id_is_none_without_valid_span() -> None:
    """Вне спана и для невалидного контекста helper возвращает `None`."""
    from opentelemetry import trace  # noqa: PLC0415 - опциональная зависимость наблюдаемости

    with trace.use_span(trace.INVALID_SPAN, end_on_exit=False):
        assert current_trace_id() is None
    assert current_trace_id() is None
