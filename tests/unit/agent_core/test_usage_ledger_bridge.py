"""Run-scoped мост usage ledger: привязка и восстановление previous-value."""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessage

from src.agent_core.agents.usage_ledger import (
    bind_usage_ledger,
    current_usage_ledger,
    reset_usage_ledger,
)
from src.infrastructure.agent_runtime.usage import UsageLedger


def test_bind_and_reset_restore_previous_ledger() -> None:
    """Вложенная привязка восстанавливает прежний ledger без ContextVar-токена."""
    # Arrange
    outer = UsageLedger()
    inner = UsageLedger()

    # Act
    previous = bind_usage_ledger(outer)
    nested_previous = bind_usage_ledger(inner)
    current_inner = current_usage_ledger()
    reset_usage_ledger(nested_previous)
    current_outer = current_usage_ledger()
    reset_usage_ledger(previous)

    # Assert
    assert current_inner is inner
    assert current_outer is outer
    assert current_usage_ledger() is None


def test_reviewer_usage_is_recorded_in_bound_ledger() -> None:
    """Сообщение ревьюера учитывается в бакете его provider/model, не в root."""
    # Arrange
    ledger = UsageLedger()
    message = AIMessage(
        content='вердикт',
        id='review-1',
        usage_metadata={'input_tokens': 7, 'output_tokens': 3, 'total_tokens': 10},
        response_metadata={'model_provider': 'mistral', 'model_name': 'review-model'},
    )
    previous = bind_usage_ledger(ledger)

    # Act
    try:
        recorded: Any = current_usage_ledger()
        assert recorded is not None
        accepted = recorded.record_message(
            message,
            provider='mistral',
            model='review-model',
            scope='subagent',
            source=('review', 1),
        )
    finally:
        reset_usage_ledger(previous)

    # Assert
    assert accepted is True
    assert ledger.bucket_tokens('mistral', 'review-model') == {
        'input_tokens': 7,
        'output_tokens': 3,
        'total_tokens': 10,
    }
    assert ledger.root_total_tokens == 0
