"""Ownership A/B и capability-граница ссылок на разговор на in-memory портах.

Владелец A создаёт ссылку на свой разговор. Пользователь B не может создать,
продлить, перечислить или отозвать ссылку чужого разговора и не меняет
sentinel-данные A/B. Получатель ссылки читает только замороженный срез до
`snapshot_seq`, без principal.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tests.support.storage import (
    InMemoryConversationRepository,
    InMemoryConversationShareRepository,
)

from src.application.conversations.dto import ConversationRecord, MessageRecord
from src.application.conversations.sharing import (
    CreateConversationShareUseCase,
    ExtendConversationShareUseCase,
    GetSharedConversationQuery,
    ListConversationSharesQuery,
    RevokeConversationSharesUseCase,
    token_hash,
)
from src.application.errors import NotFoundError

_NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
_OWNER = 'usr-owner'
_STRANGER = 'usr-stranger'
_CONVERSATION = 'conv-owner'
_SENTINEL_CONVERSATION = 'conv-stranger'
_TOKEN = 'share-token-owner'  # noqa: S105 - детерминированный тестовый токен


class _Clock:
    """Управляемое время для TTL и продления."""

    def __init__(self, moment: datetime = _NOW) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment


async def _seed() -> tuple[InMemoryConversationRepository, InMemoryConversationShareRepository]:
    """Два разговора разных владельцев с сообщениями-сентинелами."""
    conversations = InMemoryConversationRepository()
    shares = InMemoryConversationShareRepository()
    for user_id, conversation_id in ((_OWNER, _CONVERSATION), (_STRANGER, _SENTINEL_CONVERSATION)):
        await conversations.upsert(
            ConversationRecord(
                conversation_id=conversation_id,
                user_id=user_id,
                thread_id=conversation_id,
                title='Разговор',
            ),
            now=_NOW,
        )
        await conversations.append(
            MessageRecord(
                conversation_id=conversation_id,
                message_id=f'{conversation_id}-m1',
                run_id=f'{conversation_id}-run-1',
                role='user',
                content=f'Сообщение {user_id}',
            ),
            now=_NOW,
        )
    return conversations, shares


def _create(
    conversations: InMemoryConversationRepository,
    shares: InMemoryConversationShareRepository,
    *,
    clock: _Clock,
) -> CreateConversationShareUseCase:
    return CreateConversationShareUseCase(
        conversations=conversations,
        shares=shares,
        ttl=timedelta(hours=24),
        token_factory=lambda: _TOKEN,
        id_factory=lambda: 'share-owner-1',
        clock=clock,
    )


async def test_stranger_cannot_create_list_extend_or_revoke_foreign_share() -> None:
    """B получает единый отказ по чужому разговору, данные A и B не меняются."""
    # Arrange
    conversations, shares = await _seed()
    clock = _Clock()
    created, token = await _create(conversations, shares, clock=clock).execute(
        user_id=_OWNER,
        conversation_id=_CONVERSATION,
    )

    # Act / Assert: чужие операции отклоняются и не создают/не мутируют строки.
    with pytest.raises(NotFoundError):
        await _create(conversations, shares, clock=clock).execute(
            user_id=_STRANGER,
            conversation_id=_CONVERSATION,
        )
    with pytest.raises(NotFoundError):
        await ListConversationSharesQuery(conversations=conversations, shares=shares).execute(
            user_id=_STRANGER,
            conversation_id=_CONVERSATION,
        )
    with pytest.raises(NotFoundError):
        await ExtendConversationShareUseCase(
            conversations=conversations,
            shares=shares,
            clock=clock,
        ).execute(
            user_id=_STRANGER,
            conversation_id=_CONVERSATION,
            share_id=created.share_id,
        )
    with pytest.raises(NotFoundError):
        await RevokeConversationSharesUseCase(
            conversations=conversations,
            shares=shares,
            clock=clock,
        ).execute(user_id=_STRANGER, conversation_id=_CONVERSATION)

    stored_share = await shares.get_by_token_hash(token_hash(token))
    assert stored_share is not None
    assert stored_share.revoked_at is None
    assert stored_share.expires_at == created.expires_at
    assert await shares.list_for_conversation(_CONVERSATION) == (created,)
    assert len(await shares.list_for_conversation(_SENTINEL_CONVERSATION)) == 0

    # Sentinel B: разговор и его сообщение не затронуты попытками A/B.
    stranger = await conversations.get(_SENTINEL_CONVERSATION)
    assert stranger is not None
    assert stranger.user_id == _STRANGER
    assert [message.content for message in await conversations.list_messages(_SENTINEL_CONVERSATION, limit=10)] == [
        f'Сообщение {_STRANGER}'
    ]


async def test_share_token_reads_only_frozen_snapshot_without_principal() -> None:
    """Ссылка открывает срез на момент создания и не видит сообщения после него."""
    # Arrange
    conversations, shares = await _seed()
    clock = _Clock()
    created, token = await _create(conversations, shares, clock=clock).execute(
        user_id=_OWNER,
        conversation_id=_CONVERSATION,
    )
    await conversations.append(
        MessageRecord(
            conversation_id=_CONVERSATION,
            message_id='conv-owner-m2',
            run_id='conv-owner-run-2',
            role='assistant',
            content='Сообщение после среза',
        ),
        now=clock.moment,
    )

    # Act: capability-ссылка не требует user_id/principal.
    page = await GetSharedConversationQuery(
        conversations=conversations,
        shares=shares,
        clock=clock,
    ).execute(token=token)

    # Assert
    assert page.conversation_id == _CONVERSATION
    assert [message.content for message in page.messages] == [f'Сообщение {_OWNER}']
    assert page.shared_at == created.created_at
    assert created.snapshot_seq == 1

    # Через час продление владельца двигает окно, но не срез.
    clock.moment = _NOW + timedelta(hours=1)
    extended = await ExtendConversationShareUseCase(
        conversations=conversations,
        shares=shares,
        clock=clock,
    ).execute(user_id=_OWNER, conversation_id=_CONVERSATION, share_id=created.share_id)
    assert extended.expires_at == clock.moment + timedelta(hours=24)
    assert extended.snapshot_seq == created.snapshot_seq
