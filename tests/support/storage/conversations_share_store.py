"""In-memory реализация ссылок на разговор (локальный режим и тесты).

Токен хранится только хешем: как и в PostgreSQL-адаптере, восстановить ссылку
из хранилища нельзя. Отзыв выставляет `revoked_at`, запись остаётся для аудита.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.conversations.dto import ConversationShareRecord


class InMemoryConversationShareRepository:
    """Ссылки на разговоры в памяти процесса."""

    def __init__(self) -> None:
        """Инициализировать пустое хранилище."""
        self._shares: dict[str, ConversationShareRecord] = {}
        self._tokens: dict[str, str] = {}
        self._lock = asyncio.Lock()

    async def create(self, share: ConversationShareRecord, *, token_hash: str) -> ConversationShareRecord:
        """Сохранить ссылку; повтор того же токена запрещён."""
        async with self._lock:
            if token_hash in self._tokens:
                raise InvalidCommandError('Ссылка уже существует.')
            self._shares[share.share_id] = share
            self._tokens[token_hash] = share.share_id
            return share

    async def get_by_token_hash(self, token_hash: str) -> ConversationShareRecord | None:
        """Вернуть ссылку по хешу токена в любом состоянии."""
        share_id = self._tokens.get(token_hash)
        return self._shares.get(share_id) if share_id is not None else None

    async def list_for_conversation(self, conversation_id: str) -> tuple[ConversationShareRecord, ...]:
        """Вернуть неотозванные ссылки разговора от новых к старым."""
        items = [
            share
            for share in self._shares.values()
            if share.conversation_id == conversation_id and share.revoked_at is None
        ]
        items.sort(key=lambda share: (share.created_at, share.share_id), reverse=True)
        return tuple(items)

    async def extend(
        self,
        *,
        share_id: str,
        conversation_id: str,
        owner_user_id: str,
        expires_at: datetime,
    ) -> ConversationShareRecord | None:
        """Продлить неотозванную ссылку владельца."""
        async with self._lock:
            share = self._shares.get(share_id)
            if (
                share is None
                or share.conversation_id != conversation_id
                or share.owner_user_id != owner_user_id
                or share.revoked_at is not None
            ):
                return None
            updated = replace(share, expires_at=expires_at)
            self._shares[share_id] = updated
            return updated

    async def revoke_active(
        self,
        *,
        conversation_id: str,
        owner_user_id: str,
        now: datetime,
    ) -> int:
        """Отозвать неотозванные и неистёкшие ссылки владельца; вернуть число отозванных."""
        async with self._lock:
            revoked = 0
            for share_id, share in tuple(self._shares.items()):
                if (
                    share.conversation_id == conversation_id
                    and share.owner_user_id == owner_user_id
                    and share.revoked_at is None
                    and share.expires_at is not None
                    and share.expires_at > now
                ):
                    self._shares[share_id] = replace(share, revoked_at=now)
                    revoked += 1
        return revoked

    async def revoke_active_for_user(self, *, owner_user_id: str, now: datetime) -> int:
        """Отозвать все неотозванные и неистёкшие ссылки владельца во всех разговорах."""
        async with self._lock:
            revoked = 0
            for share_id, share in tuple(self._shares.items()):
                if (
                    share.owner_user_id == owner_user_id
                    and share.revoked_at is None
                    and share.expires_at is not None
                    and share.expires_at > now
                ):
                    self._shares[share_id] = replace(share, revoked_at=now)
                    revoked += 1
        return revoked


__all__ = [
    'InMemoryConversationShareRepository',
]
