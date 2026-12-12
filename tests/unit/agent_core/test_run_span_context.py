"""Родительский спан запуска привязывает корреляционные поля к логам."""

from __future__ import annotations

from src.agent_core.agent_tracing import run_span_context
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
