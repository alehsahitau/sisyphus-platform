"""Тесты тарифов моделей: приоритет ключей `provider:model` → `model` → `provider`."""

from __future__ import annotations

from src.agent_core.models.settings import LLMConfig, ModelPricingSection


def test_price_for_prefers_exact_model_key() -> None:
    """Точный ключ `provider:model` важнее общего тарифа модели и провайдера."""
    exact = ModelPricingSection(input_per_1m=1.0, output_per_1m=2.0)
    by_model = ModelPricingSection(input_per_1m=10.0, output_per_1m=20.0)
    by_provider = ModelPricingSection(input_per_1m=100.0, output_per_1m=200.0)
    cfg = LLMConfig(pricing={'openai:gpt-4.1-mini': exact, 'gpt-4.1-mini': by_model, 'openai': by_provider})

    assert cfg.price_for('openai', 'gpt-4.1-mini') == exact
    assert cfg.price_for('openai', 'other-model') == by_provider
    assert cfg.price_for('unknown', 'gpt-4.1-mini') == by_model
    assert cfg.price_for('unknown', 'unknown') is None


def test_price_for_normalizes_keys_and_lookup() -> None:
    """Ключи и аргументы нормализуются к нижнему регистру."""
    price = ModelPricingSection(input_per_1m=3.0, output_per_1m=4.0)
    cfg = LLMConfig(pricing={'OpenAI:GPT-4.1-Mini': price})

    assert cfg.price_for('OpenAI', 'GPT-4.1-Mini') == price
