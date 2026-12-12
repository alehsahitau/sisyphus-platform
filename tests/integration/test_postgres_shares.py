"""Интеграционные тесты PostgreSQL-ссылок на разговор.

Проверяется то, что нельзя доказать in-memory адаптером: хеш вместо токена,
заморозка среза по `snapshot_seq`, отзыв и каскадное удаление. Все объекты
принадлежат текущему прогону и удаляются точечно.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import pytest

from src.application.conversations.dto import ConversationRecord, ConversationShareRecord, MessageRecord
from src.application.conversations.queries import MAX_CONVERSATION_PAGE
from src.application.conversations.sharing import (
    EXPIRED_SHARE_MESSAGE,
    SHARE_TTL,
    CreateConversationShareUseCase,
    ExtendConversationShareUseCase,
    GetSharedConversationQuery,
    ListConversationSharesQuery,
    RevokeConversationSharesUseCase,
    token_hash,
)
from src.application.errors import InvalidCommandError, NotFoundError
from src.infrastructure.persistence import (
    PostgresConversationRepository,
    PostgresConversationShareRepository,
)

_NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)


async def _delete_conversation(dsn: str, conversation_id: str) -> None:
    """Удалить точный разговор (сообщения и ссылки уходят каскадом)."""
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    try:
        await connection.execute('DELETE FROM app.conversations WHERE conversation_id = $1', conversation_id)
    finally:
        await connection.close()


def _register_cleanup(registry: Any, conversation_id: str) -> None:
    """Удалить разговор текущего прогона после теста."""

    async def _cleanup() -> None:
        await _delete_conversation(registry.dsn, conversation_id)

    registry.register(_cleanup)


async def _seed(
    conversations: PostgresConversationRepository,
    *,
    conversation: str,
    user: str,
    texts: tuple[str, ...],
) -> None:
    """Создать разговор и сообщения."""
    await conversations.upsert(
        ConversationRecord(conversation_id=conversation, user_id=user, thread_id=conversation, title='Чат'),
        now=_NOW,
    )
    for index, text in enumerate(texts):
        await conversations.append(
            MessageRecord(
                conversation_id=conversation,
                message_id=f'{conversation}-{index}',
                run_id=f'{conversation}-run-{index // 2}',
                role='user' if index % 2 == 0 else 'assistant',
                content=text,
            ),
            now=_NOW,
        )


async def _assert_ttl_and_extension(
    dsn: str,
    conversations: PostgresConversationRepository,
    shares: PostgresConversationShareRepository,
    share: ConversationShareRecord,
    *,
    token: str,
    user: str,
    conversation: str,
) -> None:
    """Истечение окна, «недействительна» и продление того же токена."""
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    try:
        await connection.execute(
            'UPDATE app.conversation_shares SET expires_at = $1 WHERE share_id = $2',
            _NOW - timedelta(minutes=1),
            share.share_id,
        )
    finally:
        await connection.close()
    with pytest.raises(NotFoundError, match=EXPIRED_SHARE_MESSAGE):
        await GetSharedConversationQuery(
            conversations=conversations,
            shares=shares,
            clock=lambda: _NOW,
        ).execute(token=token)
    extended = await ExtendConversationShareUseCase(
        conversations=conversations,
        shares=shares,
        clock=lambda: _NOW,
    ).execute(user_id=user, conversation_id=conversation, share_id=share.share_id)
    assert extended.expires_at == _NOW + SHARE_TTL
    await GetSharedConversationQuery(
        conversations=conversations,
        shares=shares,
        clock=lambda: _NOW,
    ).execute(token=token)


def test_postgres_share_hash_freeze_revoke_and_cascade(
    test_dsn: str,
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Ссылка хранит хеш, замораживает срез, отзывается и удаляется каскадом."""
    ns = run_namespace
    user = ns.user('share')
    conversation = ns.conversation('share')
    token = ns.name('share-token')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            conversations = PostgresConversationRepository(pool=pool)
            shares = PostgresConversationShareRepository(pool=pool)
            await _seed(conversations, conversation=conversation, user=user, texts=('Разбери резюме', 'Готово'))
            _register_cleanup(cleanup_registry, conversation)
            creator = CreateConversationShareUseCase(
                conversations=conversations,
                shares=shares,
                token_factory=lambda: token,
                clock=lambda: _NOW,
            )
            share, created_token = await creator.execute(user_id=user, conversation_id=conversation)

            assert share.snapshot_seq > 0
            assert share.expires_at == _NOW + SHARE_TTL
            assert await shares.get_by_token_hash(token) is None
            stored = await shares.get_by_token_hash(token_hash(token))
            assert stored is not None
            assert stored.share_id == share.share_id

            # Коллизия токена даёт ту же ошибку команды, что и in-memory адаптер.
            with pytest.raises(InvalidCommandError):
                await creator.execute(user_id=user, conversation_id=conversation)

            # Ход после создания ссылки не попадает в замороженный срез.
            await conversations.append(
                MessageRecord(
                    conversation_id=conversation,
                    message_id=f'{conversation}-late',
                    run_id=f'{conversation}-run-late',
                    role='user',
                    content='Позже',
                ),
                now=_NOW,
            )
            page = await GetSharedConversationQuery(
                conversations=conversations, shares=shares, clock=lambda: _NOW
            ).execute(
                token=created_token,
            )
            assert [message.content for message in page.messages] == ['Разбери резюме', 'Готово']

            await _assert_ttl_and_extension(
                test_dsn,
                conversations,
                shares,
                share,
                token=created_token,
                user=user,
                conversation=conversation,
            )

            revoker = RevokeConversationSharesUseCase(
                conversations=conversations,
                shares=shares,
                clock=lambda: _NOW,
            )
            assert await revoker.execute(user_id=user, conversation_id=conversation) == 1
            revoked = await shares.get_by_token_hash(token_hash(token))
            assert revoked is not None
            assert revoked.revoked_at is not None
            with pytest.raises(NotFoundError):
                await GetSharedConversationQuery(
                    conversations=conversations, shares=shares, clock=lambda: _NOW
                ).execute(
                    token=created_token,
                )

            # Удаление разговора убирает и ссылки.
            await _delete_conversation(test_dsn, conversation)
            connection = await asyncpg.connect(dsn=test_dsn, timeout=3.0)
            try:
                left = await connection.fetchval(
                    'SELECT COUNT(*) FROM app.conversation_shares WHERE conversation_id = $1',
                    conversation,
                )
            finally:
                await connection.close()
            assert left == 0
        finally:
            await pool.close()

    selector_run(_scenario())


def test_share_scope_list_and_revoke_on_postgres(  # noqa: C901, PLR0915 - линейный ACL-сценарий
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Список и отзыв ограничены владельцем; истёкшая ссылка не отзывается."""
    ns = run_namespace
    owner = ns.user('share-owner')
    other = ns.user('share-other')
    owned_conversation = ns.conversation('share-owned')
    foreign_conversation = ns.conversation('share-foreign')
    owner_token = ns.name('share-owner-token')
    foreign_token = ns.name('share-foreign-token')
    expired_token = ns.name('share-expired-token')
    expired_share_id = ns.name('share-expired')

    async def _register_prefix_cleanup() -> None:
        async def _cleanup() -> None:
            connection = await asyncpg.connect(dsn=cleanup_registry.dsn, timeout=3.0)
            try:
                await connection.execute(
                    'DELETE FROM app.conversations WHERE conversation_id LIKE $1',
                    f'{ns.name("")}%',
                )
            finally:
                await connection.close()

        cleanup_registry.register(_cleanup)

    async def _scenario() -> tuple[list[str], str, bool, int, bool, bool, bool, bool, bool, int, bool]:  # noqa: PLR0915
        pool = await pg_pool_factory(max_size=2)
        try:
            conversations = PostgresConversationRepository(pool=pool)
            shares = PostgresConversationShareRepository(pool=pool)
            await _seed(conversations, conversation=owned_conversation, user=owner, texts=('Вопрос', 'Ответ'))
            await _seed(conversations, conversation=foreign_conversation, user=other, texts=('Чужой вопрос',))
            await _register_prefix_cleanup()

            creator = CreateConversationShareUseCase(
                conversations=conversations,
                shares=shares,
                token_factory=lambda: owner_token,
                clock=lambda: _NOW,
            )
            share, token = await creator.execute(user_id=owner, conversation_id=owned_conversation)
            await CreateConversationShareUseCase(
                conversations=conversations,
                shares=shares,
                token_factory=lambda: foreign_token,
                clock=lambda: _NOW,
            ).execute(user_id=other, conversation_id=foreign_conversation)
            await shares.create(
                ConversationShareRecord(
                    share_id=expired_share_id,
                    conversation_id=owned_conversation,
                    owner_user_id=owner,
                    snapshot_seq=2,
                    created_at=_NOW - SHARE_TTL,
                    expires_at=_NOW - timedelta(seconds=1),
                ),
                token_hash=token_hash(expired_token),
            )

            listed = await ListConversationSharesQuery(conversations=conversations, shares=shares).execute(
                user_id=owner,
                conversation_id=owned_conversation,
            )
            listed_ids = sorted(item.share_id for item in listed)
            foreign_list_denied = False
            try:
                await ListConversationSharesQuery(conversations=conversations, shares=shares).execute(
                    user_id=other,
                    conversation_id=owned_conversation,
                )
            except NotFoundError:
                foreign_list_denied = True

            revoked = await shares.revoke_active(
                conversation_id=owned_conversation,
                owner_user_id=owner,
                now=_NOW,
            )
            expired = await shares.get_by_token_hash(token_hash(expired_token))
            revoked_link_denied = False
            try:
                await GetSharedConversationQuery(
                    conversations=conversations,
                    shares=shares,
                    clock=lambda: _NOW,
                ).execute(token=token)
            except NotFoundError:
                revoked_link_denied = True
            revoked_extension_denied = False
            try:
                await ExtendConversationShareUseCase(
                    conversations=conversations,
                    shares=shares,
                    clock=lambda: _NOW,
                ).execute(user_id=owner, conversation_id=owned_conversation, share_id=share.share_id)
            except NotFoundError:
                revoked_extension_denied = True

            foreign_operations_denied = True
            for operation in (
                lambda: CreateConversationShareUseCase(conversations=conversations, shares=shares).execute(
                    user_id=other,
                    conversation_id=owned_conversation,
                ),
                lambda: RevokeConversationSharesUseCase(conversations=conversations, shares=shares).execute(
                    user_id=other,
                    conversation_id=owned_conversation,
                ),
                lambda: ExtendConversationShareUseCase(conversations=conversations, shares=shares).execute(
                    user_id=other,
                    conversation_id=owned_conversation,
                    share_id=share.share_id,
                ),
            ):
                try:
                    await operation()
                except NotFoundError:
                    continue
                foreign_operations_denied = False

            foreign_revoke_count = await shares.revoke_active(
                conversation_id=owned_conversation,
                owner_user_id=other,
                now=_NOW,
            )
            validation_denied = True
            for invalid in (
                lambda: CreateConversationShareUseCase(conversations=conversations, shares=shares).execute(
                    user_id='',
                    conversation_id=owned_conversation,
                ),
                lambda: CreateConversationShareUseCase(conversations=conversations, shares=shares).execute(
                    user_id=owner,
                    conversation_id='',
                ),
                lambda: GetSharedConversationQuery(conversations=conversations, shares=shares).execute(token=''),
                lambda: GetSharedConversationQuery(conversations=conversations, shares=shares).execute(
                    token=owner_token,
                    limit=0,
                ),
                lambda: GetSharedConversationQuery(conversations=conversations, shares=shares).execute(
                    token=owner_token,
                    limit=MAX_CONVERSATION_PAGE + 1,
                ),
            ):
                try:
                    await invalid()
                except InvalidCommandError:
                    continue
                validation_denied = False

            unknown_token_denied = False
            try:
                await GetSharedConversationQuery(
                    conversations=conversations,
                    shares=shares,
                    clock=lambda: _NOW,
                ).execute(token=ns.name('share-unknown'))
            except NotFoundError:
                unknown_token_denied = True

            return (
                listed_ids,
                share.share_id,
                foreign_list_denied,
                revoked,
                expired.revoked_at is None if expired is not None else False,
                revoked_link_denied,
                revoked_extension_denied,
                foreign_operations_denied,
                unknown_token_denied,
                foreign_revoke_count,
                validation_denied,
            )
        finally:
            await pool.close()

    (
        listed_ids,
        owned_share_id,
        foreign_list_denied,
        revoked,
        expired_unrevoked,
        revoked_denied,
        extend_denied,
        foreign_denied,
        unknown_denied,
        foreign_revoke_count,
        validation_denied,
    ) = selector_run(_scenario())

    assert listed_ids == sorted([owned_share_id, expired_share_id])
    assert foreign_list_denied is True
    assert revoked == 1
    assert expired_unrevoked is True
    assert revoked_denied is True
    assert extend_denied is True
    assert foreign_denied is True
    assert unknown_denied is True
    assert foreign_revoke_count == 0
    assert validation_denied is True
