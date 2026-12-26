"""Run-scoped ledger usage: бакеты, дедупликация, бюджет и price hook."""

from __future__ import annotations

from langchain_core.messages import AIMessage, AIMessageChunk

from src.agent_core.models.settings import ModelPricingSection
from src.infrastructure.agent_runtime.usage import UsageLedger


def test_ledger_splits_buckets_by_provider_model_and_uses_price_hook() -> None:
    """Родитель и субагент с разными provider/model попадают в отдельные бакеты."""
    # Arrange
    prices = {('ollama', 'parent-model'): ModelPricingSection(input_per_1m=2.0, output_per_1m=4.0)}
    hook_calls: list[tuple[str, str]] = []

    def _hook(provider: str, model: str) -> ModelPricingSection | None:
        hook_calls.append((provider, model))
        return prices.get((provider, model))

    ledger = UsageLedger(price_hook=_hook)
    parent = AIMessage(
        content='root',
        id='root-1',
        usage_metadata={'input_tokens': 1_000_000, 'output_tokens': 500_000, 'total_tokens': 1_500_000},
        response_metadata={'model_provider': 'ollama', 'model_name': 'parent-model'},
    )
    subagent = AIMessage(
        content='sub',
        id='sub-1',
        usage_metadata={'input_tokens': 200_000, 'output_tokens': 100_000, 'total_tokens': 300_000},
        response_metadata={'model_provider': 'mistral', 'model_name': 'sub-model'},
    )

    # Act
    assert ledger.record_message(parent, provider='ollama', model='ignored-parent', scope='root') is True
    assert ledger.record_message(subagent, provider='mistral', model='ignored-sub', scope='subagent') is True

    # Assert
    assert ledger.bucket_tokens('ollama', 'parent-model') == {
        'input_tokens': 1_000_000,
        'output_tokens': 500_000,
        'total_tokens': 1_500_000,
    }
    assert ledger.bucket_tokens('mistral', 'sub-model') == {
        'input_tokens': 200_000,
        'output_tokens': 100_000,
        'total_tokens': 300_000,
    }
    assert ledger.usage_payload() == {
        'input_tokens': 1_200_000,
        'output_tokens': 600_000,
        'total_tokens': 1_800_000,
    }
    assert ledger.root_input_tokens == 1_000_000
    assert ledger.root_output_tokens == 500_000
    assert ledger.root_total_tokens == 1_500_000
    assert ledger.bucket_cost_usd('ollama', 'parent-model') == 4.0
    assert ledger.bucket_cost_usd('mistral', 'sub-model') is None
    assert ('ollama', 'parent-model') in hook_calls


def test_ledger_uses_response_metadata_token_usage_and_fallback_model() -> None:
    """`response_metadata.token_usage` и фактическая модель ответа учитываются без `usage_metadata`."""
    # Arrange
    ledger = UsageLedger()
    message = AIMessage(
        content='ответ',
        id='resp-1',
        response_metadata={
            'model_provider': 'openai',
            'model_name': 'actual-model',
            'token_usage': {'prompt_tokens': 10, 'completion_tokens': 4, 'total_tokens': 14},
        },
    )

    # Act
    added = ledger.record_message(message, provider='ollama', model='default-model', scope='subagent')

    # Assert
    assert added is True
    assert ledger.bucket_tokens('openai', 'actual-model') == {
        'input_tokens': 10,
        'output_tokens': 4,
        'total_tokens': 14,
    }
    assert ledger.bucket_tokens('ollama', 'default-model') is None
    assert ledger.root_total_tokens == 0


def test_ledger_deduplicates_by_message_id_and_usage_hash() -> None:
    """Один usage из потока, снимка и состояния не считается дважды."""
    # Arrange
    ledger = UsageLedger()
    usage = {'input_tokens': 7, 'output_tokens': 3, 'total_tokens': 10}
    same_id = AIMessage(content='Готово', id='msg-1', usage_metadata=usage)
    chunk_without_id = AIMessageChunk(content='Гот', usage_metadata=usage)
    snapshot_without_id = AIMessage(content='Готово целиком', usage_metadata=usage)
    other_usage = AIMessage(
        content='Другой ответ',
        usage_metadata={'input_tokens': 2, 'output_tokens': 1, 'total_tokens': 3},
    )

    # Act
    first = ledger.record_message(same_id, provider='ollama', model='qwen3:8b')
    duplicate_id = ledger.record_message(same_id, provider='ollama', model='qwen3:8b')
    chunk_added = ledger.record_message(chunk_without_id, provider='ollama', model='qwen3:8b')
    snapshot_duplicate = ledger.record_message(snapshot_without_id, provider='ollama', model='qwen3:8b')
    other_added = ledger.record_message(other_usage, provider='ollama', model='qwen3:8b')

    # Assert
    assert first is True
    assert duplicate_id is False
    assert chunk_added is True
    assert snapshot_duplicate is False
    assert other_added is True
    assert ledger.usage_payload() == {'input_tokens': 16, 'output_tokens': 7, 'total_tokens': 23}


def test_ledger_marks_token_budget_immediately_on_subagent_usage() -> None:
    """Превышение `max_total_tokens` субагентом сразу помечает бюджет и не повторяется."""
    # Arrange
    reasons: list[str] = []
    ledger = UsageLedger(max_total_tokens=10, on_budget_exceeded=reasons.append)
    root = AIMessage(
        content='root',
        id='root-1',
        usage_metadata={'input_tokens': 4, 'output_tokens': 2, 'total_tokens': 6},
    )
    subagent = AIMessage(
        content='sub',
        id='sub-1',
        usage_metadata={'input_tokens': 3, 'output_tokens': 2, 'total_tokens': 5},
    )
    extra = AIMessage(
        content='extra',
        id='extra-1',
        usage_metadata={'input_tokens': 1, 'output_tokens': 0, 'total_tokens': 1},
    )

    # Act
    ledger.record_message(root, provider='ollama', model='parent-model', scope='root')
    assert reasons == []
    ledger.record_message(subagent, provider='mistral', model='sub-model', scope='subagent')
    ledger.record_message(extra, provider='mistral', model='sub-model', scope='subagent')

    # Assert
    assert ledger.total_tokens == 12
    assert reasons == ['token_budget']


def test_ledger_separates_same_usage_without_id_by_source() -> None:
    """Одинаковый usage без id от разных вызовов не схлопывается, но дубли внутри source — да."""
    # Arrange
    ledger = UsageLedger()
    message = AIMessage(content='ok', usage_metadata={'input_tokens': 1, 'output_tokens': 1, 'total_tokens': 2})
    first_source = object()
    second_source = object()

    # Act
    ledger.record_message(message, provider='ollama', model='parent', source=first_source)
    ledger.record_message(message, provider='mistral', model='sub', scope='subagent', source=second_source)
    ledger.record_message(message, provider='ollama', model='parent', source=first_source)
    ledger.record_message(message, provider='ollama', model='parent', source=first_source)

    # Assert
    assert ledger.total_tokens == 4


def test_ledger_seeds_prior_root_usage_without_triggering_budget_hook() -> None:
    """Usage предыдущих сегментов resume входит в root-итог и бакет без повторного сигнала."""
    # Arrange
    reasons: list[str] = []
    ledger = UsageLedger(max_total_tokens=5, on_budget_exceeded=reasons.append)

    # Act
    ledger.seed_root_usage('ollama', 'qwen3:8b', {'input_tokens': 5, 'output_tokens': 3, 'total_tokens': 8})

    # Assert
    assert reasons == []
    assert ledger.root_total_tokens == 8
    assert ledger.bucket_tokens('ollama', 'qwen3:8b') == {
        'input_tokens': 5,
        'output_tokens': 3,
        'total_tokens': 8,
    }


def test_ledger_records_normalized_anthropic_cache_tokens() -> None:
    """`input_token_details` (cache_read/cache_creation/1h) входят в usage и бакет."""
    # Arrange
    ledger = UsageLedger()
    message = AIMessage(
        content='ответ',
        id='cache-1',
        usage_metadata={
            'input_tokens': 300,
            'output_tokens': 20,
            'total_tokens': 320,
            'input_token_details': {
                'cache_read': 180,
                'cache_creation': 0,
                'ephemeral_5m_input_tokens': 30,
                'ephemeral_1h_input_tokens': 70,
            },
        },
    )

    # Act
    ledger.record_message(message, provider='anthropic', model='claude-sonnet-4')

    # Assert
    assert ledger.cache_read_tokens == 180
    assert ledger.cache_creation_tokens == 100
    assert ledger.usage_payload() == {
        'input_tokens': 300,
        'output_tokens': 20,
        'total_tokens': 320,
        'cache_read_tokens': 180,
        'cache_creation_tokens': 100,
    }
    assert ledger.bucket_tokens('anthropic', 'claude-sonnet-4') == {
        'input_tokens': 300,
        'output_tokens': 20,
        'total_tokens': 320,
        'cache_read_tokens': 180,
        'cache_creation_tokens': 100,
    }


def test_ledger_records_raw_openai_and_anthropic_cache_tokens() -> None:
    """Сырые `token_usage` OpenAI и Anthropic дают cache-метрики без `input_token_details`."""
    # Arrange
    ledger = UsageLedger()
    openai_message = AIMessage(
        content='openai',
        id='raw-openai',
        response_metadata={
            'token_usage': {
                'prompt_tokens': 100,
                'completion_tokens': 10,
                'total_tokens': 110,
                'prompt_tokens_details': {'cached_tokens': 64, 'cache_write_tokens': 8},
            },
        },
    )
    anthropic_message = AIMessage(
        content='anthropic',
        id='raw-anthropic',
        response_metadata={
            'token_usage': {
                'input_tokens': 50,
                'output_tokens': 5,
                'cache_read_input_tokens': 20,
                'cache_creation_input_tokens': 10,
            },
        },
    )

    # Act
    ledger.record_message(openai_message, provider='openai', model='gpt-4o')
    ledger.record_message(anthropic_message, provider='anthropic', model='claude-sonnet-4')

    # Assert
    assert ledger.cache_read_tokens == 84
    assert ledger.cache_creation_tokens == 18
    assert ledger.usage_payload() == {
        'input_tokens': 150,
        'output_tokens': 15,
        'total_tokens': 165,
        'cache_read_tokens': 84,
        'cache_creation_tokens': 18,
    }


def test_ledger_carries_cache_tokens_in_resume_prior_usage() -> None:
    """Повторный сегмент resume сохраняет cache-метрики прошлого сегмента."""
    # Arrange
    ledger = UsageLedger()

    # Act
    ledger.seed_root_usage(
        'openai',
        'gpt-4o',
        {
            'input_tokens': 100,
            'output_tokens': 10,
            'total_tokens': 110,
            'cache_read_tokens': 40,
            'cache_creation_tokens': 5,
        },
    )

    # Assert
    assert ledger.cache_read_tokens == 40
    assert ledger.cache_creation_tokens == 5
