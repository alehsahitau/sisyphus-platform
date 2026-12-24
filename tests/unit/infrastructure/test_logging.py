"""Тесты логирования/наблюдаемости (часть старого монолита)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from src.agent_core.agent_tracing import (
    current_trace_id,
    current_traceparent,
    trace_context,
)
from src.infrastructure.logging import (
    FATAL,
    AppLogger,
    ContextLogger,
    LoggingConfig,
    bind_log_context,
    clear_log_context,
    current_log_context,
    get_logger,
    log_context,
)
from tests.unit.infrastructure._observability_helpers import (
    _capture_json_logs,
    _parse_json_lines,
)

if TYPE_CHECKING:
    import pytest


def test_fatal_level_and_app_logger_support() -> None:
    """Проверить регистрацию уровня `FATAL` (50) в `LoggingConfig`, `AppLogger` и `ContextLogger`."""
    assert FATAL == 50
    assert LoggingConfig.parse_level('FATAL') == 50
    assert LoggingConfig.parse_level('fatal') == 50

    clear_log_context()
    buf, _ = _capture_json_logs()
    log = get_logger('test_fatal_mod')
    ctx_log = get_logger('test_fatal_ctx', component='persistence')
    assert isinstance(log, AppLogger)
    assert isinstance(ctx_log, ContextLogger)

    log.fatal('критический сбой пула БД', extra={'dsn': 'postgresql://admin:supersecret@localhost:5432/db'})
    ctx_log.fatal('критический отказ коллектора', extra={'api_key': 'sk-1234567890abcdef1234567890abcdef'})

    records = _parse_json_lines(buf)
    assert len(records) == 2
    assert records[0]['level'] == 'FATAL'
    assert records[0]['message'] == 'критический сбой пула БД'
    assert records[0]['dsn'] == '<SECRET>'
    assert records[1]['level'] == 'FATAL'
    assert records[1]['component'] == 'persistence'
    assert records[1]['api_key'] == '<SECRET>'


def test_json_record_carries_stand_env_field(monkeypatch: pytest.MonkeyPatch) -> None:
    """JSON-запись помечает стенд полем `env`, а не внутренним `profile`."""
    # Arrange
    monkeypatch.setenv('APP_ENV', 'test')
    clear_log_context()
    buf, log = _capture_json_logs()

    # Act
    log.info('запуск принят', extra={'run_id': 'run-1'})

    # Assert
    record = _parse_json_lines(buf)[-1]
    assert record['env'] == 'test'
    assert 'profile' not in record
    assert record['run_id'] == 'run-1'


def test_masking_filter_masks_extra_fields_and_exception_tracebacks() -> None:
    """Регрессия: `MaskingFilter` обязан маскировать поля `extra` и текст `exc_info` (traceback)."""
    clear_log_context()
    buf, _ = _capture_json_logs()
    log = get_logger('test_mask_extra')

    try:
        raise RuntimeError('Сбой авторизации с ключом sk-1234567890abcdef1234567890abcdef для user@example.com')
    except RuntimeError:
        log.exception(
            'ошибка внешнего вызова',
            extra={
                'authorization': 'Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc123456789',
                'user_email': 'ivan.petrov@example.com',
                'nested': {'password': 'my-secret-password', 'note': 'тел +7 999 123-45-67'},
            },
        )

    records = _parse_json_lines(buf)
    assert len(records) == 1
    rec = records[0]
    assert rec['level'] == 'ERROR'
    assert rec['authorization'] == '<SECRET>'
    assert rec['user_email'] == '<EMAIL>'
    assert rec['nested']['password'] == '<SECRET>'  # noqa: S105 - проверка маскирования
    assert rec['nested']['note'] == 'тел <PHONE>'
    assert 'sk-1234567890abcdef1234567890abcdef' not in rec['exception']
    assert 'user@example.com' not in rec['exception']
    assert '<API_KEY>' in rec['exception']
    assert '<EMAIL>' in rec['exception']


def test_log_context_and_trace_context_correlation() -> None:
    """Проверить сквозное обогащение логов полями `log_context`, `trace_context` и `trace_id`/`span_id`."""
    clear_log_context()
    buf, _ = _capture_json_logs()
    log = get_logger('test_ctx_correlation')

    bind_log_context(tenant='cis')
    assert current_log_context() == {'tenant': 'cis'}

    with trace_context(
        session_id='sess-777',
        user_id='user-42',
        metadata={
            'agent': 'assistant',
            'thread_id': 'thr-9',
            'run_id': 'run-5',
            'email': 'secret@example.com',
        },
        tags=['chat'],
    ):
        log.info('сообщение внутри trace_context', extra={'step': 'scoring'})

    with log_context(session_id='sess-override'):
        log.debug('переопределение в явном extra', extra={'session_id': 'explicit-sess'})

    clear_log_context()
    assert current_log_context() == {}

    records = _parse_json_lines(buf)
    assert len(records) == 2
    first = records[0]
    assert first['tenant'] == 'cis'
    assert first['session_id'] == 'sess-777'
    assert first['user_id'] == 'user-42'
    assert first['agent'] == 'assistant'
    assert first['thread_id'] == 'thr-9'
    assert first['run_id'] == 'run-5'
    assert first['step'] == 'scoring'

    second = records[1]
    assert second['session_id'] == 'explicit-sess'


def test_src_namespace_logs_are_json_and_masked() -> None:
    """Логи слоёв через stdlib `logging.getLogger('src.*')` попадают в общий хендлер и маскируются.

    `src/application` не импортирует `src.infrastructure`, поэтому пишет стандартным `logging`.
    Без привязки namespace `src.*` такие записи уходили бы в root без форматтера и без
    `MaskingFilter` — в обход инварианта «PII не попадает в логи».
    """
    buf, _ = _capture_json_logs()
    logging.getLogger('src.application.runs.turn').warning('обращение пользователя ivan@example.com')

    records = _parse_json_lines(buf)
    turn_records = [r for r in records if 'обращение пользователя' in str(r.get('message', ''))]
    assert turn_records, f'запись из namespace src.* не дошла до хендлера: {records}'
    assert turn_records[0]['message'].endswith('<EMAIL>')
    assert turn_records[0].get('logger') or turn_records[0].get('name')


def test_context_logger_process() -> None:
    """`ContextLogger.process` сливает постоянный контекст с `extra` вызова."""
    logger = get_logger('test_module', user_id='u-1')
    assert isinstance(logger, ContextLogger)
    msg, kwargs = logger.process('hello', {'extra': {'step': 1}})
    assert msg == 'hello'
    assert kwargs['extra']['user_id'] == 'u-1'
    assert kwargs['extra']['step'] == 1


def test_logger_and_context_share_trace_ids_from_active_otel_span() -> None:
    """Один helper даёт логгеру и `current_trace_id`/`current_traceparent` один trace."""
    from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415 - ленивый импорт OTel

    clear_log_context()
    buf, _ = _capture_json_logs()
    log = get_logger('test.trace.parity')
    tracer = TracerProvider().get_tracer('test.trace.parity')

    with tracer.start_as_current_span('active') as span:
        context = span.get_span_context()
        trace_id = current_trace_id()
        trace_parent = current_traceparent()
        log.info('событие внутри активного спана')

    record = next(item for item in _parse_json_lines(buf) if item['message'] == 'событие внутри активного спана')
    expected_trace = f'{context.trace_id:032x}'
    expected_span = f'{context.span_id:016x}'
    assert trace_id == expected_trace
    assert record['trace_id'] == expected_trace
    assert record['span_id'] == expected_span
    assert trace_parent == f'00-{expected_trace}-{expected_span}-{int(context.trace_flags):02x}'
    assert current_trace_id() is None
    assert current_traceparent() is None


def test_logger_and_context_share_langchain_span_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без активного OTel-спана оба consumers берут trace/span из LangChain-контекста."""
    from opentelemetry.trace import SpanContext, TraceFlags  # noqa: PLC0415 - ленивый импорт OTel

    class _FakeLangChainSpan:
        def __init__(self, context: SpanContext) -> None:
            self._context = context

        def get_span_context(self) -> SpanContext:
            return self._context

    span_context = SpanContext(
        trace_id=int('a' * 32, 16),
        span_id=int('b' * 16, 16),
        is_remote=False,
        trace_flags=TraceFlags(1),
    )
    monkeypatch.setattr(
        'openinference.instrumentation.langchain.get_current_span',
        lambda: _FakeLangChainSpan(span_context),
    )
    clear_log_context()
    buf, _ = _capture_json_logs()
    log = get_logger('test.trace.langchain')

    assert current_trace_id() == 'a' * 32
    assert current_traceparent() == f'00-{"a" * 32}-{"b" * 16}-01'
    log.info('событие из LangChain-контекста')

    record = next(item for item in _parse_json_lines(buf) if item['message'] == 'событие из LangChain-контекста')
    assert record['trace_id'] == 'a' * 32
    assert record['span_id'] == 'b' * 16
