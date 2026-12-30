"""Сборка сервиса безопасного извлечения вложений чата в composition root."""

from __future__ import annotations

from functools import lru_cache

from src.application.chat_attachments import ChatAttachmentService
from src.infrastructure.chat_attachments import DeterministicChatTextExtractor

__all__ = ['get_chat_attachment_service']


@lru_cache(maxsize=1)
def get_chat_attachment_service() -> ChatAttachmentService:
    """Вернуть singleton `ChatAttachmentService` поверх платформенного экстрактора текста."""
    return ChatAttachmentService(DeterministicChatTextExtractor())
