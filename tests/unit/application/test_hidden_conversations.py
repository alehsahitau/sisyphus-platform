"""Скрытые разговоры исследований не попадают в обычные чтения и ссылки."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tests.support.storage import (
    InMemoryConversationReadModel,
    InMemoryConversationRepository,
    InMemoryConversationShareRepository,
    InMemoryProposalRepository,
    InMemoryRunEventStore,
    InMemoryRunMessageQueue,
    InMemoryRunRepository,
)

from src.application.conversations.deletion import DeleteConversationUseCase
from src.application.conversations.dto import (
    CONVERSATION_KIND_CHAT,
    CONVERSATION_KIND_RESEARCH,
    ConversationDeleteStatus,
    ConversationRecord,
    ConversationShareRecord,
    MessageRecord,
)
from src.application.conversations.queries import (
    GetConversationMessagesQuery,
    GetConversationPageQuery,
    ListConversationsQuery,
    ListConversationSummariesQuery,
)
from src.application.conversations.sharing import (
    CreateConversationShareUseCase,
    GetSharedConversationQuery,
    token_hash,
)
from src.application.conversations.snapshot import GetConversationSnapshotQuery
from src.application.conversations.state import GetConversationStateQuery
from src.application.errors import NotFoundError
from src.application.runs.dto import RunRecord

_NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
_OWNER = 'user-a'
_STRANGER = 'user-b'
_CHAT = 'conv-chat'
_RESEARCH = 'conv-research'
_LEGACY_TOKEN = 'token-legacy'  # noqa: S105 - детерминированный тестовый токен


async def _stack() -> tuple[
    InMemoryConversationRepository,
    InMemoryRunRepository,
    InMemoryConversationShareRepository,
    InMemoryConversationReadModel,
]:
    """Два разговора владельца: обычный чат и скрытое исследование."""
    conversations = InMemoryConversationRepository()
    runs = InMemoryRunRepository(conversations=conversations)
    conversations.attach_runs(runs)
    events = InMemoryRunEventStore(runs=runs)
    runs.attach_events(events)
    shares = InMemoryConversationShareRepository()
    proposals = InMemoryProposalRepository()
    queue = InMemoryRunMessageQueue(conversations=conversations, runs=runs)
    model = InMemoryConversationReadModel(
        conversations=conversations,
        runs=runs,
        proposals=proposals,
        events=events,
        run_messages=queue,
    )
    for conversation_id, kind, content in (
        (_CHAT, CONVERSATION_KIND_CHAT, 'Обычный вопрос'),
        (_RESEARCH, CONVERSATION_KIND_RESEARCH, 'Скрытый вопрос'),
    ):
        await conversations.upsert(
            ConversationRecord(
                conversation_id=conversation_id,
                user_id=_OWNER,
                thread_id=conversation_id,
                title=content,
                conversation_kind=kind,
            ),
            now=_NOW,
        )
        await conversations.append(
            MessageRecord(
                conversation_id=conversation_id,
                message_id=f'{conversation_id}-m1',
                run_id=f'{conversation_id}-run',
                role='user',
                content=content,
            ),
            now=_NOW,
        )
    return conversations, runs, shares, model


async def test_normal_queries_list_and_read_only_chat() -> None:
    """Список, карточка и страницы сообщений видят только `chat`."""
    conversations, _runs, _shares, model = await _stack()
    list_query = ListConversationsQuery(conversations=conversations)
    summaries = ListConversationSummariesQuery(read_model=model)

    rows = await list_query.execute(user_id=_OWNER)
    summary_rows = await summaries.execute(actor_user_id=_OWNER)
    stranger_rows = await list_query.execute(user_id=_STRANGER)

    assert [item.conversation_id for item in rows] == [_CHAT]
    assert [item.conversation_id for item in summary_rows] == [_CHAT]
    assert stranger_rows == ()
    assert await conversations.get(_RESEARCH) is None
    with pytest.raises(NotFoundError):
        await GetConversationPageQuery(conversations=conversations).execute(
            user_id=_OWNER,
            conversation_id=_RESEARCH,
        )
    with pytest.raises(NotFoundError):
        await GetConversationMessagesQuery(conversations=conversations).execute(
            conversation_id=_RESEARCH,
            actor_user_id=_OWNER,
        )
    with pytest.raises(NotFoundError):
        await GetConversationMessagesQuery(conversations=conversations).execute(
            conversation_id=_RESEARCH,
            actor_user_id=_STRANGER,
        )


async def test_read_model_state_and_snapshot_hide_research() -> None:
    """Композитные чтения скрытого разговора дают единый отказ."""
    _conversations, _runs, _shares, model = await _stack()

    assert await model.read_state(conversation_id=_RESEARCH, actor_user_id=_OWNER) is None
    assert (
        await model.read_snapshot(
            conversation_id=_RESEARCH,
            actor_user_id=_OWNER,
            message_limit=10,
            event_limit=10,
            after_seq=-1,
        )
        is None
    )
    with pytest.raises(NotFoundError):
        await GetConversationStateQuery(read_model=model).execute(
            conversation_id=_RESEARCH,
            actor_user_id=_OWNER,
        )
    with pytest.raises(NotFoundError):
        await GetConversationSnapshotQuery(read_model=model).execute(
            conversation_id=_RESEARCH,
            actor_user_id=_OWNER,
        )


async def test_sharing_rejects_creation_and_reading_for_research() -> None:
    """Ссылку на скрытый разговор нельзя создать и открыть даже по сохранённой записи."""
    conversations, _runs, shares, _model = await _stack()
    creator = CreateConversationShareUseCase(
        conversations=conversations,
        shares=shares,
        clock=lambda: _NOW,
        token_factory=lambda: 'token-research',
        id_factory=lambda: 'share-1',
    )

    with pytest.raises(NotFoundError):
        await creator.execute(user_id=_OWNER, conversation_id=_RESEARCH)
    with pytest.raises(NotFoundError):
        await creator.execute(user_id=_STRANGER, conversation_id=_RESEARCH)

    await shares.create(
        ConversationShareRecord(
            share_id='share-legacy',
            conversation_id=_RESEARCH,
            owner_user_id=_OWNER,
            snapshot_seq=1,
            created_at=_NOW,
            expires_at=_NOW + timedelta(hours=24),
        ),
        token_hash=token_hash(_LEGACY_TOKEN),
    )
    with pytest.raises(NotFoundError):
        await GetSharedConversationQuery(
            conversations=conversations,
            shares=shares,
            clock=lambda: _NOW,
        ).execute(token=_LEGACY_TOKEN)


async def test_delete_hidden_is_absent_even_with_active_run_and_preserves_sentinel() -> None:
    """Удаление обычным сценарием не трогает скрытый разговор и не раскрывает его запуск."""
    conversations, runs, _shares, _model = await _stack()
    run = await runs.create(
        RunRecord(
            run_id='research-run',
            conversation_id=_RESEARCH,
            thread_id=_RESEARCH,
            user_id=_OWNER,
            agent_id='research_assistant',
            execution_class='research',
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    use_case = DeleteConversationUseCase(conversations=conversations, runs=runs, clock=lambda: _NOW)

    owner_result = await use_case.execute(user_id=_OWNER, conversation_id=_RESEARCH)
    stranger_result = await use_case.execute(user_id=_STRANGER, conversation_id=_RESEARCH)

    assert owner_result.status is ConversationDeleteStatus.ABSENT
    assert stranger_result.status is ConversationDeleteStatus.ABSENT
    assert await runs.get(run.run_id) is not None
    assert [item.content for item in await conversations.list_messages(_RESEARCH, limit=10)] == ['Скрытый вопрос']
    assert await conversations.get(_CHAT) is not None
