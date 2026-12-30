"""Хуки поверхности диалога: ответвление и переписывание последней реплики.

Mixin вынесен из `conversation.py` ради лимита размера модуля: поверхности
(`ChatState`, `SupportChatState`) наследуют безопасные ответы и переопределяют
только то, что умеют.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

__all__ = ['SurfaceHooksMixin']


class SurfaceHooksMixin(rx.State, mixin=True):
    """Базовые capability-флаги и хуки хода для поверхностей диалога."""

    @classmethod
    def supports_fork(cls) -> bool:
        """Умеет ли поверхность ответвлять диалог (виджет поддержки — нет)."""
        return False

    @classmethod
    def supports_rewrite(cls) -> bool:
        """Умеет ли поверхность переписывать последнюю реплику (поддержка — нет)."""
        return False

    @classmethod
    def supports_composer_context(cls) -> bool:
        """Умеет ли поверхность выбирать контекст через меню «Контекст»."""
        return False

    @classmethod
    def supports_file_attachments(cls) -> bool:
        """Умеет ли поверхность прикреплять локальные текстовые файлы к черновику."""
        return False

    def _transform_outgoing_prompt(self, prompt: str) -> str:
        """Хук преобразования текста пользователя до добавления текстовых вложений.

        Предназначен для префиксных команд уровня поверхности (например `/compact`),
        чтобы текст пользователя всегда шёл первым, а вложения — строго после него.
        """
        return prompt

    async def _after_turn_accepted(self, container: Any, *, user_id: str) -> None:  # noqa: ARG002 - переопределяют наследники
        """Хук после принятия хода; база ничего не догружает."""
        return

    def _post_turn_redirect(self, conversation_id: str) -> Any:  # noqa: ARG002 - переопределяют наследники
        """Куда увести после хода; база не меняет адрес."""
        return None

    async def _prepare_turn_conversation(self, container: Any, *, user_id: str) -> bool:  # noqa: ARG002 - переопределяют наследники
        """Хук поверхности перед приёмом хода; `False` отменяет отправку."""
        return True
