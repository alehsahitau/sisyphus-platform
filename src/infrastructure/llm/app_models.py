"""Сборка app-модели из разрешённого `ModelResolver` соединения.

Проверки провайдера/модели/credential уже выполнены резолвером; здесь только
подставляются разрешённые `provider_id`, `model` и ключ в общий механизм
`get_chat_model`, который сохраняет аргументы каталога `[models.*]` и кэш.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel

    from src.agent_core.models.settings import LLMConfig

__all__ = ['build_app_chat_model']


def build_app_chat_model(
    *,
    provider_id: str,
    model: str = '',
    api_key: str | None = None,
    config: LLMConfig | None = None,
    cache: bool = True,
    overrides: dict[str, Any] | None = None,
) -> BaseChatModel:
    """Собрать чат-модель app-соединения по разрешённой цели резолвера."""
    from src.agent_core.models.factory import get_chat_model_for_target  # noqa: PLC0415 - разрыв цикла импортов

    return get_chat_model_for_target(
        provider_id,
        config=config,
        model=model,
        api_key=api_key,
        cache=cache,
        overrides=overrides,
    )
