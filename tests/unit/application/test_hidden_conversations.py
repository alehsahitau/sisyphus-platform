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
    CONVERSATION_KIND_SUBAGENT,
    SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP,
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
from src.application.conversations.search import SessionSearchService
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
_SUBAGENT = 'conv-subagent'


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
        (_SUBAGENT, CONVERSATION_KIND_SUBAGENT, 'Скрытая фоновая задача'),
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
    for hidden_id in (_RESEARCH, _SUBAGENT):
        assert await conversations.get(hidden_id) is None
        with pytest.raises(NotFoundError):
            await GetConversationPageQuery(conversations=conversations).execute(
                user_id=_OWNER,
                conversation_id=hidden_id,
            )
        with pytest.raises(NotFoundError):
            await GetConversationMessagesQuery(conversations=conversations).execute(
                conversation_id=hidden_id,
                actor_user_id=_OWNER,
            )
        with pytest.raises(NotFoundError):
            await GetConversationMessagesQuery(conversations=conversations).execute(
                conversation_id=hidden_id,
                actor_user_id=_STRANGER,
            )


async def test_read_model_state_and_snapshot_hide_hidden_kinds() -> None:
    """Композитные чтения скрытых разговоров дают единый отказ."""
    _conversations, _runs, _shares, model = await _stack()

    for hidden_id in (_RESEARCH, _SUBAGENT):
        assert await model.read_state(conversation_id=hidden_id, actor_user_id=_OWNER) is None
        assert (
            await model.read_snapshot(
                conversation_id=hidden_id,
                actor_user_id=_OWNER,
                message_limit=10,
                event_limit=10,
                after_seq=-1,
            )
            is None
        )
        with pytest.raises(NotFoundError):
            await GetConversationStateQuery(read_model=model).execute(
                conversation_id=hidden_id,
                actor_user_id=_OWNER,
            )
        with pytest.raises(NotFoundError):
            await GetConversationSnapshotQuery(read_model=model).execute(
                conversation_id=hidden_id,
                actor_user_id=_OWNER,
            )


async def test_sharing_rejects_creation_and_reading_for_hidden_kinds() -> None:
    """Ссылку на скрытый разговор нельзя создать и открыть даже по сохранённой записи."""
    conversations, _runs, shares, _model = await _stack()
    creator = CreateConversationShareUseCase(
        conversations=conversations,
        shares=shares,
        clock=lambda: _NOW,
        token_factory=lambda: 'token-hidden',
        id_factory=lambda: 'share-1',
    )

    for hidden_id in (_RESEARCH, _SUBAGENT):
        with pytest.raises(NotFoundError):
            await creator.execute(user_id=_OWNER, conversation_id=hidden_id)
        with pytest.raises(NotFoundError):
            await creator.execute(user_id=_STRANGER, conversation_id=hidden_id)

        token = f'token-{hidden_id}'
        await shares.create(
            ConversationShareRecord(
                share_id=f'share-{hidden_id}',
                conversation_id=hidden_id,
                owner_user_id=_OWNER,
                snapshot_seq=1,
                created_at=_NOW,
                expires_at=_NOW + timedelta(hours=24),
            ),
            token_hash=token_hash(token),
        )
        with pytest.raises(NotFoundError):
            await GetSharedConversationQuery(
                conversations=conversations,
                shares=shares,
                clock=lambda: _NOW,
            ).execute(token=token)


async def test_search_by_title_keeps_whitelist_and_hides_subagent() -> None:
    """Поиск по заголовку намеренно видит chat/research, но не subagent."""
    _conversations, _runs, _shares, model = await _stack()
    service = SessionSearchService(read_model=model)

    hits = await service.search(user_id=_OWNER, query='вопрос')
    subagent_hits = await service.search(user_id=_OWNER, query='фоновая')

    assert [hit.conversation_id for hit in hits] == [_RESEARCH, _CHAT]
    assert subagent_hits == ()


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
    subagent_run = await runs.create(
        RunRecord(
            run_id='subagent-run',
            conversation_id=_SUBAGENT,
            thread_id=_SUBAGENT,
            user_id=_OWNER,
            agent_id='subagent.code_worker',
            execution_class='subagent',
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    use_case = DeleteConversationUseCase(conversations=conversations, runs=runs, clock=lambda: _NOW)

    owner_results = [
        await use_case.execute(user_id=_OWNER, conversation_id=hidden) for hidden in (_RESEARCH, _SUBAGENT)
    ]
    stranger_results = [
        await use_case.execute(user_id=_STRANGER, conversation_id=hidden) for hidden in (_RESEARCH, _SUBAGENT)
    ]

    assert [item.status for item in owner_results] == [ConversationDeleteStatus.ABSENT, ConversationDeleteStatus.ABSENT]
    assert [item.status for item in stranger_results] == [
        ConversationDeleteStatus.ABSENT,
        ConversationDeleteStatus.ABSENT,
    ]
    assert await runs.get(run.run_id) is not None
    assert await runs.get(subagent_run.run_id) is not None
    assert [item.content for item in await conversations.list_messages(_RESEARCH, limit=10)] == ['Скрытый вопрос']
    assert [item.content for item in await conversations.list_messages(_SUBAGENT, limit=10)] == [
        'Скрытая фоновая задача'
    ]
    assert await conversations.get(_CHAT) is not None


async def test_system_origin_input_is_hidden_but_followup_answer_is_visible() -> None:
    """Служебный вход followup скрыт из ленты/страниц/шаринга, ответ ассистента виден."""
    # Arrange
    conversations, _runs, shares, model = await _stack()
    await conversations.append(
        MessageRecord(
            conversation_id=_CHAT,
            message_id='chat-m2',
            run_id='chat-run',
            role='assistant',
            content='Обычный ответ',
            created_at=_NOW,
        ),
        now=_NOW,
    )
    hidden_input = await conversations.append(
        MessageRecord(
            conversation_id=_CHAT,
            message_id='followup-input',
            run_id='followup-run',
            role='user',
            content='Служебный вход продолжения',
            metadata={'origin': SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP},
            created_at=_NOW,
        ),
        now=_NOW,
    )
    followup_answer = await conversations.append(
        MessageRecord(
            conversation_id=_CHAT,
            message_id='followup-answer',
            run_id='followup-run',
            role='assistant',
            content='Ответ продолжения',
            created_at=_NOW,
        ),
        now=_NOW,
    )
    assert hidden_input is not None
    assert followup_answer is not None
    service = SessionSearchService(read_model=model)

    # Act
    page = await GetConversationPageQuery(conversations=conversations).execute(
        user_id=_OWNER,
        conversation_id=_CHAT,
    )
    messages_page = await GetConversationMessagesQuery(conversations=conversations).execute(
        conversation_id=_CHAT,
        actor_user_id=_OWNER,
        limit=2,
    )
    snapshot = await GetConversationSnapshotQuery(read_model=model).execute(
        conversation_id=_CHAT,
        actor_user_id=_OWNER,
    )
    state = await GetConversationStateQuery(read_model=model).execute(
        conversation_id=_CHAT,
        actor_user_id=_OWNER,
    )
    summaries = await ListConversationSummariesQuery(read_model=model).execute(actor_user_id=_OWNER)
    created, token = await CreateConversationShareUseCase(
        conversations=conversations,
        shares=shares,
        clock=lambda: _NOW,
        token_factory=lambda: 'token-followup',
        id_factory=lambda: 'share-followup',
    ).execute(user_id=_OWNER, conversation_id=_CHAT)
    shared = await GetSharedConversationQuery(
        conversations=conversations,
        shares=shares,
        clock=lambda: _NOW,
    ).execute(token=token)
    search_hits = await service.search(user_id=_OWNER, query='обычный')
    run_user_messages = await conversations.list_user_messages_for_run('followup-run')

    # Assert
    expected = [('user', 'Обычный вопрос'), ('assistant', 'Обычный ответ'), ('assistant', 'Ответ продолжения')]
    assert [(item.role, item.content) for item in page.messages] == expected
    assert [(item.role, item.content) for item in snapshot.messages] == expected
    assert [(item.role, item.content) for item in messages_page.messages] == expected[1:]
    assert messages_page.has_more is True
    assert messages_page.next_before_seq == 2
    assert messages_page.message_seq == followup_answer.seq
    assert state.message_seq == followup_answer.seq
    assert [item.last_message_seq for item in summaries if item.conversation_id == _CHAT] == [followup_answer.seq]
    assert created.snapshot_seq == followup_answer.seq
    assert [(item.role, item.content) for item in shared.messages] == expected
    assert [hit.conversation_id for hit in search_hits] == [_CHAT]
    assert run_user_messages == ()
    assert await conversations.get_message_by_run('followup-run', role='assistant') == followup_answer
    assert len(conversations._messages[_CHAT]) == 4
    # Служебный вход хранится для дедупликации, но не считается репликой пользователя.
    assert hidden_input.content not in [item.content for item in page.messages]
