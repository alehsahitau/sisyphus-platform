"""Ссылки на read-only просмотр разговора.

Сценарии:
    * `CreateConversationShareUseCase` — владелец создаёт ссылку на 24 часа;
      возвращается единственный экземпляр токена, в БД остаётся SHA-256;
    * `ExtendConversationShareUseCase` — владелец продлевает конкретную ссылку
      ещё на 24 часа (истёкшая снова открывается по тому же URL);
    * `RevokeConversationSharesUseCase` — владелец отзывает активные ссылки;
    * `ListConversationSharesQuery` — состояние ссылок разговора для панели;
    * `GetSharedConversationQuery` — просмотр замороженного среза по токену.

Ссылка не расширяет права: она только читает сообщения до `snapshot_seq`
(роль, текст, оговорка). Продолжить запуск, изменить данные, увидеть служебный
журнал или metadata сообщений (citations) через неё нельзя.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

from src.application.chat_attachments import split_prompt_and_attachments
from src.application.conversations.dto import ConversationShareRecord, SharedConversationPage
from src.application.conversations.queries import MAX_CONVERSATION_PAGE
from src.application.errors import InvalidCommandError, NotFoundError
from src.application.shared.time_limits import ONE_DAY_TTL

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.conversations.dto import MessageRecord
    from src.application.conversations.ports import ConversationRepositoryPort, ConversationShareStorePort

__all__ = [
    'EXPIRED_SHARE_MESSAGE',
    'SHARE_TTL',
    'UNIFORM_SHARE_DENIAL',
    'CreateConversationShareUseCase',
    'ExtendConversationShareUseCase',
    'GetSharedConversationQuery',
    'ListConversationSharesQuery',
    'RevokeConversationSharesUseCase',
    'token_hash',
]

_log = logging.getLogger(__name__)

#: Окно доступа к ссылке; продление сдвигает его от текущего момента.
SHARE_TTL = ONE_DAY_TTL

#: Одинаковый ответ для неизвестной, отозванной и удалённой ссылки.
UNIFORM_SHARE_DENIAL = 'Ссылка недоступна.'

#: Истёкшая, но не отозванная ссылка: токен уже был у получателя.
EXPIRED_SHARE_MESSAGE = 'Ссылка недействительна.'


def token_hash(token: str) -> str:
    """SHA-256 токена ссылки для хранения и поиска."""
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _require_actor(user_id: str) -> str:
    """Проверить непустой идентификатор пользователя."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь для ссылки на разговор.')
    return user_id.strip()


def _require_conversation(conversation_id: str) -> str:
    """Проверить непустой идентификатор разговора."""
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        raise InvalidCommandError('Не указан разговор.')
    return conversation_id.strip()


async def _owned_conversation(
    conversations: ConversationRepositoryPort,
    *,
    actor: str,
    conversation_id: str,
) -> None:
    """Проверить, что разговор существует и принадлежит пользователю.

    Raises:
        NotFoundError: Если разговор не найден или чужой; существование
            не подтверждается.
    """
    conversation = await conversations.get(conversation_id)
    if conversation is None or conversation.user_id != actor:
        raise NotFoundError('Разговор не найден.', details={'conversation_id': conversation_id})


class CreateConversationShareUseCase:
    """Создать ссылку на read-only просмотр разговора на 24 часа."""

    def __init__(
        self,
        *,
        conversations: ConversationRepositoryPort,
        shares: ConversationShareStorePort,
        ttl: timedelta = SHARE_TTL,
        token_factory: Callable[[], str] | None = None,
        id_factory: Callable[[], str] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            conversations: Хранилище разговоров и сообщений.
            shares: Хранилище ссылок.
            ttl: Окно доступа (тесты подменяют коротким).
            token_factory: Генератор токена (тесты подменяют детерминированным).
            id_factory: Генератор `share_id`.
            clock: Источник времени.
        """
        self._conversations = conversations
        self._shares = shares
        self._ttl = ttl
        self._token_factory = token_factory or (lambda: secrets.token_urlsafe(32))
        self._id_factory = id_factory or (lambda: uuid4().hex)
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(self, *, user_id: str, conversation_id: str) -> tuple[ConversationShareRecord, str]:
        """Создать ссылку и вернуть её запись вместе с токеном.

        Токен возвращается только здесь: восстановить его из БД нельзя.

        Args:
            user_id: Владелец разговора (проверенный principal).
            conversation_id: Разговор, который открывается по ссылке.

        Returns:
            Запись ссылки и сырой токен для URL.

        Raises:
            InvalidCommandError: Если идентификаторы пусты.
            NotFoundError: Если разговор не найден или принадлежит другому.
        """
        actor = _require_actor(user_id)
        target = _require_conversation(conversation_id)
        await _owned_conversation(self._conversations, actor=actor, conversation_id=target)

        snapshot_seq = await self._conversations.last_message_seq(target)
        now = self._clock()
        token = self._token_factory()
        share = ConversationShareRecord(
            share_id=self._id_factory(),
            conversation_id=target,
            owner_user_id=actor,
            snapshot_seq=snapshot_seq,
            created_at=now,
            expires_at=now + self._ttl,
        )
        created = await self._shares.create(share, token_hash=token_hash(token))
        _log.info(
            'ссылка на разговор создана',
            extra={
                'user_id': actor,
                'share_id': created.share_id,
                'conversation_id': target,
                'snapshot_seq': snapshot_seq,
            },
        )
        return created, token


class ExtendConversationShareUseCase:
    """Продлить ссылку ещё на 24 часа от текущего момента."""

    def __init__(
        self,
        *,
        conversations: ConversationRepositoryPort,
        shares: ConversationShareStorePort,
        ttl: timedelta = SHARE_TTL,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            conversations: Хранилище разговоров (ACL владельца).
            shares: Хранилище ссылок.
            ttl: Новое окно доступа.
            clock: Источник времени.
        """
        self._conversations = conversations
        self._shares = shares
        self._ttl = ttl
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(self, *, user_id: str, conversation_id: str, share_id: str) -> ConversationShareRecord:
        """Продлить неотозванную ссылку владельца.

        Args:
            user_id: Владелец разговора.
            conversation_id: Разговор.
            share_id: Идентификатор ссылки из панели (не токен).

        Returns:
            Обновлённая запись с новым `expires_at`.

        Raises:
            InvalidCommandError: Если идентификаторы пусты.
            NotFoundError: Если разговор чужой или ссылка отозвана/не найдена.
        """
        actor = _require_actor(user_id)
        target = _require_conversation(conversation_id)
        if not isinstance(share_id, str) or not share_id.strip():
            raise InvalidCommandError('Не указана ссылка для продления.')
        await _owned_conversation(self._conversations, actor=actor, conversation_id=target)

        updated = await self._shares.extend(
            share_id=share_id.strip(),
            conversation_id=target,
            owner_user_id=actor,
            expires_at=self._clock() + self._ttl,
        )
        if updated is None:
            _log.warning(
                'ссылка не продлена: отозвана, истекла или не найдена',
                extra={'user_id': actor, 'share_id': share_id.strip(), 'conversation_id': target},
            )
            raise NotFoundError(UNIFORM_SHARE_DENIAL)
        _log.info(
            'ссылка на разговор продлена',
            extra={'user_id': actor, 'share_id': updated.share_id, 'conversation_id': target},
        )
        return updated


class ListConversationSharesQuery:
    """Состояние ссылок разговора для панели владельца."""

    def __init__(self, *, conversations: ConversationRepositoryPort, shares: ConversationShareStorePort) -> None:
        """Собрать запрос.

        Args:
            conversations: Хранилище разговоров (ACL владельца).
            shares: Хранилище ссылок.
        """
        self._conversations = conversations
        self._shares = shares

    async def execute(self, *, user_id: str, conversation_id: str) -> tuple[ConversationShareRecord, ...]:
        """Вернуть неотозванные ссылки разговора (активные и истёкшие).

        Raises:
            InvalidCommandError: Если идентификаторы пусты.
            NotFoundError: Если разговор не найден или чужой.
        """
        actor = _require_actor(user_id)
        target = _require_conversation(conversation_id)
        await _owned_conversation(self._conversations, actor=actor, conversation_id=target)
        return await self._shares.list_for_conversation(target)


class RevokeConversationSharesUseCase:
    """Отозвать активные ссылки разговора."""

    def __init__(
        self,
        *,
        conversations: ConversationRepositoryPort,
        shares: ConversationShareStorePort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            conversations: Хранилище разговоров (ACL владельца).
            shares: Хранилище ссылок.
            clock: Источник времени.
        """
        self._conversations = conversations
        self._shares = shares
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(self, *, user_id: str, conversation_id: str) -> int:
        """Отозвать все неотозванные ссылки; вернуть их число.

        Args:
            user_id: Владелец разговора.
            conversation_id: Разговор.

        Returns:
            Сколько ссылок отозвано.

        Raises:
            InvalidCommandError: Если идентификаторы пусты.
            NotFoundError: Если разговор не найден или принадлежит другому.
        """
        actor = _require_actor(user_id)
        target = _require_conversation(conversation_id)
        await _owned_conversation(self._conversations, actor=actor, conversation_id=target)
        revoked = await self._shares.revoke_active(
            conversation_id=target,
            owner_user_id=actor,
            now=self._clock(),
        )
        if revoked:
            _log.info(
                'ссылки на разговор отозваны',
                extra={'user_id': actor, 'conversation_id': target, 'count': revoked},
            )
        else:
            _log.debug('активных ссылок для отзыва не было', extra={'conversation_id': target})
        return revoked


class GetSharedConversationQuery:
    """Прочитать замороженный срез разговора по токену ссылки."""

    def __init__(
        self,
        *,
        conversations: ConversationRepositoryPort,
        shares: ConversationShareStorePort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать запрос.

        Args:
            conversations: Хранилище разговоров и сообщений.
            shares: Хранилище ссылок.
            clock: Источник времени (проверка TTL).
        """
        self._conversations = conversations
        self._shares = shares
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(
        self,
        *,
        token: str,
        limit: int = MAX_CONVERSATION_PAGE,
    ) -> SharedConversationPage:
        """Вернуть сообщения до среза ссылки.

        Ссылка — capability: валидный токен открывает срез без входа, поэтому
        получатель может быть неавторизованным. Токен не даёт доступа к run,
        HITL, памяти или инструментам.

        Args:
            token: Сырой токен из URL.
            limit: Размер страницы (1..`MAX_CONVERSATION_PAGE`).

        Returns:
            Разговор и сообщения на момент создания ссылки.

        Raises:
            InvalidCommandError: Если токен или `limit` некорректны.
            NotFoundError: Если ссылка неизвестна/отозвана (единый отказ),
                истекла или разговор удалён.
        """
        if not isinstance(token, str) or not token.strip():
            raise InvalidCommandError('Не указана ссылка на разговор.')
        if not 1 <= limit <= MAX_CONVERSATION_PAGE:
            raise InvalidCommandError(
                f'Размер страницы должен быть в диапазоне 1..{MAX_CONVERSATION_PAGE}.',
                details={'limit': limit},
            )

        share = await self._shares.get_by_token_hash(token_hash(token.strip()))
        if share is None or share.revoked_at is not None:
            _log.debug(
                'ссылка не открыта',
                extra={'reason': 'unknown_or_revoked', 'share_id': share.share_id if share is not None else None},
            )
            raise NotFoundError(UNIFORM_SHARE_DENIAL)
        expires_at = share.expires_at
        if expires_at is None or expires_at <= self._clock():
            _log.debug('ссылка не открыта: истекла', extra={'share_id': share.share_id})
            raise NotFoundError(EXPIRED_SHARE_MESSAGE)
        conversation = await self._conversations.get(share.conversation_id)
        if conversation is None:
            _log.debug('ссылка не открыта: разговор удалён', extra={'share_id': share.share_id})
            raise NotFoundError(UNIFORM_SHARE_DENIAL)
        messages = await self._conversations.list_messages_until(
            share.conversation_id,
            max_seq=share.snapshot_seq,
            limit=limit,
        )
        # Share — публичная capability-ссылка: metadata сообщений (citations)
        # и скрытые тела `<attached_file>` не входят в срез.
        sanitized = tuple(_sanitize_shared_message(message) for message in messages)
        return SharedConversationPage(
            conversation_id=conversation.conversation_id,
            title=conversation.title,
            messages=sanitized,
            shared_at=share.created_at,
        )


def _sanitize_shared_message(message: MessageRecord) -> MessageRecord:
    """Убрать metadata и скрытый текст `<attached_file>` из публичного среза."""
    content = message.content
    if message.role == 'user':
        content, _attached = split_prompt_and_attachments(content)
    return replace(message, content=content, metadata={})
