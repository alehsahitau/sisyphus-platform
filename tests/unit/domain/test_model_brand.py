"""Определение бренда модели по идентификатору без провайдера."""

from __future__ import annotations

import pytest

from src.domain.model_brand import MODEL_BRANDS, infer_model_brand


@pytest.mark.parametrize(
    ('model_id', 'expected'),
    [
        ('Qwen/Qwen3-8B', 'qwen'),
        ('qwen3:8b', 'qwen'),
        ('deepseek-r1:8b', 'deepseek'),
        ('deepseek-ai/DeepSeek-R1', 'deepseek'),
        ('anthropic/claude-sonnet-4', 'anthropic'),
        ('claude-3-5-haiku', 'anthropic'),
        ('openai/gpt-oss-120b', 'openai'),
        ('gpt-4.1-mini', 'openai'),
        ('o3-mini', 'openai'),
        ('o1-preview', 'openai'),
        ('chatgpt-4o', 'openai'),
        ('google/gemini-2.5-pro', 'google'),
        ('gemini-2.5-flash', 'google'),
        ('mistralai/mistral-large-2411', 'mistral'),
        ('ministral-8b', 'mistral'),
        ('codestral-latest', 'mistral'),
        ('meta-llama/llama-3.3-70b-instruct', 'meta'),
        ('llama3.1:8b', 'meta'),
        ('moonshotai/kimi-k2', 'moonshot'),
        ('kimi-k2', 'moonshot'),
        ('z-ai/glm-4.6', 'zhipu'),
        ('glm-4.6', 'zhipu'),
        ('x-ai/grok-4', 'xai'),
        ('grok-4', 'xai'),
    ],
)
def test_infer_model_brand_normalizes_case_and_ollama_tags(model_id: str, expected: str) -> None:
    """Бренд выводится из идентификатора модели независимо от провайдера и регистра."""
    # Act
    brand = infer_model_brand(model_id)

    # Assert
    assert brand == expected
    assert brand in MODEL_BRANDS


def test_infer_model_brand_returns_empty_string_for_unknown() -> None:
    """Неизвестная или пустая модель — честный fallback без догадок."""
    assert infer_model_brand('acme-custom-7b') == ''
    assert infer_model_brand('   ') == ''
    assert infer_model_brand('') == ''
