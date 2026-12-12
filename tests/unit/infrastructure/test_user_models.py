"""Сборка пользовательской модели: responses API не сохраняет диалог у провайдера."""

from __future__ import annotations

from langchain_openai import ChatOpenAI

from src.domain.llm_provider import LLMCompatibility, UserLLMProvider
from src.infrastructure.llm.user_models import build_user_chat_model


def _provider(compatibility: LLMCompatibility) -> UserLLMProvider:
    """Провайдер с заданным протоколом."""
    return UserLLMProvider(
        provider_id='custom',
        user_id='usr-1',
        label='Custom',
        base_url='https://llm.example.com/v1',
        compatibility=compatibility,
        default_model='gpt-5',
    )


def test_responses_api_disables_server_side_storage() -> None:
    """`openai_responses` не оставляет историю запуска на стороне провайдера."""
    model = build_user_chat_model(
        _provider(LLMCompatibility.OPENAI_RESPONSES),
        model='gpt-5',
        api_key='test-key',
    )

    assert isinstance(model, ChatOpenAI)
    assert model.use_responses_api is True
    assert model.store is False
    # Без include зашифрованный reasoning не вернётся, и следующий ход потеряет
    # его даже при `store=False`.
    assert model.include == ['reasoning.encrypted_content']
