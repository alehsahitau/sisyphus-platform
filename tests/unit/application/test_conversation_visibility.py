"""Видимость скрытых разговоров и служебных запусков: константы и двойники."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from tests.support.storage import (
    InMemoryConversationRepository,
    InMemoryMemoryWorkspaceRepository,
    InMemoryRunEventStore,
    InMemoryRunFinalizer,
    InMemoryRunRepository,
)
from tests.support.storage.skill_curator_store import InMemorySkillCuratorStore

from src.application.conversations.dto import (
    BACKGROUND_EXECUTION_CLASSES,
    CONVERSATION_KIND_CHAT,
    CONVERSATION_KIND_RESEARCH,
    CONVERSATION_KIND_SUBAGENT,
    CURATION_EXCLUDED_EXECUTION_CLASSES,
    HIDDEN_CONVERSATION_KINDS,
    SEARCH_CONVERSATION_KINDS,
    SYSTEM_ORIGIN_EXECUTION_CLASSES,
    SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP,
    TRIGGER_EXCLUDED_EXECUTION_CLASSES,
    USER_RUN_LIST_EXCLUDED_CLASSES,
    ConversationRecord,
    MessageRecord,
    conversation_kind_for,
    is_system_origin_metadata,
)
from src.application.conversations.history import ConversationHistoryService
from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.application.memory_workspace.dto import MemoryCurationMessage, MemoryCurationRun
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunRecord
from src.application.runs.worker import RunWorker
from src.application.runs.worker_finalize import WorkerFinalizeMixin

_NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)


def test_visibility_constants_are_single_source() -> None:
    """Скрытые виды, фоновые и системные классы заданы явными наборами."""
    assert sorted(HIDDEN_CONVERSATION_KINDS) == ['research', 'subagent']
    assert sorted(BACKGROUND_EXECUTION_CLASSES) == ['subagent']
    assert sorted(SYSTEM_ORIGIN_EXECUTION_CLASSES) == ['subagent_followup']
    assert sorted(SEARCH_CONVERSATION_KINDS) == ['chat', 'research']
    assert 'subagent' not in SEARCH_CONVERSATION_KINDS
    assert sorted(USER_RUN_LIST_EXCLUDED_CLASSES) == [
        'research',
        'speculative_fork',
        'subagent',
        'subagent_followup',
    ]
    assert sorted(CURATION_EXCLUDED_EXECUTION_CLASSES) == ['research', 'speculative_fork', 'subagent']
    assert sorted(TRIGGER_EXCLUDED_EXECUTION_CLASSES) == [
        'scheduled',
        'speculative_fork',
        'subagent',
        'subagent_followup',
    ]


def test_conversation_kind_for_maps_execution_classes() -> None:
    """Фоновый класс получает скрытый вид, research — свой, остальные — chat."""
    assert conversation_kind_for('subagent') == CONVERSATION_KIND_SUBAGENT
    assert conversation_kind_for('research') == CONVERSATION_KIND_RESEARCH
    for execution_class in ('interactive', 'goal', 'watch', 'scheduled', 'speculative_fork', 'subagent_followup'):
        assert conversation_kind_for(execution_class) == CONVERSATION_KIND_CHAT


def test_system_origin_metadata_detection() -> None:
    """Служебный вход определяется по metadata.origin, роль ответа не скрывается."""
    assert is_system_origin_metadata({'origin': SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP}) is True
    assert is_system_origin_metadata({'origin': 'manual'}) is False
    assert is_system_origin_metadata({}) is False
    assert is_system_origin_metadata(None) is False
    user_message = MessageRecord(
        conversation_id='c1',
        message_id='m1',
        run_id='r1',
        role='user',
        content='служебный вход',
        metadata={'origin': SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP},
    )
    assistant_message = MessageRecord(
        conversation_id='c1',
        message_id='m2',
        run_id='r1',
        role='assistant',
        content='ответ',
        metadata={'origin': SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP},
    )
    assert user_message.is_system_origin is True
    assert assistant_message.is_system_origin is False


async def test_history_title_and_visible_messages_ignore_system_origin_input() -> None:
    """Служебный вход не становится заголовком и не виден в ленте, ответ виден."""
    # Arrange
    conversations = InMemoryConversationRepository()
    history = ConversationHistoryService(conversations=conversations, clock=lambda: _NOW)

    # Act: служебный вход создаёт разговор, но не задаёт заголовок.
    stored = await history.record_user_message(
        conversation_id='conv-followup',
        user_id='u1',
        thread_id='conv-followup',
        agent_id='assistant',
        run_id='run-followup',
        content='Служебный вход продолжения',
        metadata={'origin': SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP},
    )
    answer = await history.record_assistant_message(
        conversation_id='conv-followup',
        user_id='u1',
        thread_id='conv-followup',
        agent_id='assistant',
        run_id='run-followup',
        content='Ответ продолжения',
    )

    # Assert
    assert stored is not None
    assert answer is not None
    conversation = await conversations.get('conv-followup')
    assert conversation is not None
    assert conversation.title == ''
    assert [item.content for item in await conversations.list_messages('conv-followup', limit=10)] == [
        'Ответ продолжения'
    ]
    assert await conversations.last_message_seq('conv-followup') == answer.seq
    assert await conversations.list_user_messages_for_run('run-followup') == ()
    assert len(conversations._messages['conv-followup']) == 2


async def test_history_title_uses_normal_user_message() -> None:
    """Обычный ход по-прежнему задаёт заголовок разговора."""
    conversations = InMemoryConversationRepository()
    history = ConversationHistoryService(conversations=conversations, clock=lambda: _NOW)

    await history.record_user_message(
        conversation_id='conv-chat',
        user_id='u1',
        thread_id='conv-chat',
        agent_id='assistant',
        run_id='run-chat',
        content='  Обычный вопрос  ',
    )

    conversation = await conversations.get('conv-chat')
    assert conversation is not None
    assert conversation.title == 'Обычный вопрос'


async def test_final_reply_uses_single_conversation_kind_helper() -> None:
    """Финализация скрытого subagent-запуска пишет ответ без конфликта вида разговора."""
    # Arrange
    conversations = InMemoryConversationRepository()
    history = ConversationHistoryService(conversations=conversations, clock=lambda: _NOW)
    await conversations.upsert(
        ConversationRecord(
            conversation_id='conv-subagent',
            user_id='u1',
            thread_id='conv-subagent',
            conversation_kind=CONVERSATION_KIND_SUBAGENT,
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    record = RunRecord(
        run_id='run-subagent',
        conversation_id='conv-subagent',
        thread_id='conv-subagent',
        user_id='u1',
        agent_id='subagent.code_worker',
        execution_class='subagent',
        created_at=_NOW,
    )

    # Act
    final_reply = WorkerFinalizeMixin._final_reply(record, {'final_text': 'Готово'})
    saved = await history.record_final_reply(
        conversation_id=record.conversation_id,
        user_id=record.user_id,
        thread_id=record.thread_id,
        agent_id=record.agent_id,
        run_id=record.run_id,
        payload={'status': RunStatus.COMPLETED.value, 'final_text': 'Готово'},
        conversation_kind=conversation_kind_for(record.execution_class),
    )
    bad_kind = await history.record_final_reply(
        conversation_id=record.conversation_id,
        user_id=record.user_id,
        thread_id=record.thread_id,
        agent_id=record.agent_id,
        run_id='run-wrong-kind',
        payload={'status': RunStatus.COMPLETED.value, 'final_text': 'Ошибка'},
        conversation_kind=CONVERSATION_KIND_CHAT,
    )

    # Assert
    assert final_reply is not None
    assert final_reply.conversation.conversation_kind == CONVERSATION_KIND_SUBAGENT
    assert saved is True
    assert bad_kind is False
    assert [item.content for item in await conversations.list_messages('conv-subagent', limit=10)] == ['Готово']
    assert await conversations.get('conv-subagent') is None
    for execution_class, expected in (
        ('subagent_followup', CONVERSATION_KIND_CHAT),
        ('research', CONVERSATION_KIND_RESEARCH),
    ):
        reply = WorkerFinalizeMixin._final_reply(
            RunRecord(
                run_id=f'run-{execution_class}',
                conversation_id='conv',
                thread_id='conv',
                user_id='u1',
                agent_id='assistant',
                execution_class=execution_class,
                created_at=_NOW,
            ),
            {'final_text': 'Ответ'},
        )
        assert reply is not None
        assert reply.conversation.conversation_kind == expected


class _FinalExecutor:
    """Исполнитель с единственным финальным ответом."""

    async def stream(self, request: Any) -> Any:
        del request
        yield RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': 'Ответ воркера'})
        yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


class _Resumer:
    async def resume(self, request: Any) -> Any:
        del request
        if False:  # pragma: no cover
            yield RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value})


async def test_worker_finalize_subagent_run_writes_hidden_conversation_history() -> None:
    """Worker сохраняет ответ скрытого subagent-разговора той же транзакцией вида."""
    # Arrange
    runs = InMemoryRunRepository()
    events = InMemoryRunEventStore(runs=runs)
    coordinator = RunCoordinator(
        runs=runs,
        events=events,
        clock=lambda: _NOW,
        finalizer=InMemoryRunFinalizer(runs=runs, events=events),
    )
    conversations = InMemoryConversationRepository()
    await conversations.upsert(
        ConversationRecord(
            conversation_id='conv-subagent',
            user_id='u1',
            thread_id='conv-subagent',
            conversation_kind=CONVERSATION_KIND_SUBAGENT,
            created_at=_NOW,
            updated_at=_NOW,
        ),
        now=_NOW,
    )
    history = ConversationHistoryService(conversations=conversations, clock=lambda: _NOW)
    record = await coordinator.accept(
        conversation_id='conv-subagent',
        thread_id='conv-subagent',
        user_id='u1',
        agent_id='subagent.code_worker',
        execution_class='subagent',
    )
    await coordinator.save_input(run_id=record.run_id, prompt='Задача воркеру')
    worker = RunWorker(
        runs=coordinator,
        executor=_FinalExecutor(),
        resumer=_Resumer(),
        worker_id='worker-visibility',
        history=history,
    )

    # Act
    assert await worker.tick() == 1

    # Assert
    stored = await coordinator.get(record.run_id)
    assert stored is not None
    assert stored.status is RunStatus.COMPLETED
    assert [item.content for item in await conversations.list_messages('conv-subagent', limit=10)] == ['Ответ воркера']
    assert conversations._conversations['conv-subagent'].conversation_kind == CONVERSATION_KIND_SUBAGENT


async def test_memory_curation_store_filters_hidden_runs_and_system_origin_input() -> None:
    """In-memory куратор памяти повторяет SQL-фильтры скрытых и служебных данных."""
    store = InMemoryMemoryWorkspaceRepository()
    store.curation_runs['u1'] = [
        MemoryCurationRun(
            run_id='run-visible',
            conversation_id='conv-visible',
            created_at=_NOW.replace(hour=10),
            execution_class='interactive',
            conversation_kind=CONVERSATION_KIND_CHAT,
        ),
        MemoryCurationRun(
            run_id='run-followup',
            conversation_id='conv-visible',
            created_at=_NOW.replace(hour=11),
            execution_class=SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP,
            conversation_kind=CONVERSATION_KIND_CHAT,
        ),
        MemoryCurationRun(
            run_id='run-subagent',
            conversation_id='conv-subagent',
            created_at=_NOW,
            execution_class='subagent',
            conversation_kind=CONVERSATION_KIND_SUBAGENT,
        ),
    ]
    store.curation_messages['run-visible'] = [
        MemoryCurationMessage(run_id='run-visible', role='user', content='Обычный вопрос'),
        MemoryCurationMessage(run_id='run-visible', role='assistant', content='Обычный ответ'),
    ]
    store.curation_messages['run-followup'] = [
        MemoryCurationMessage(
            run_id='run-followup',
            role='user',
            content='Служебный вход продолжения',
            metadata={'origin': SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP},
        ),
        MemoryCurationMessage(run_id='run-followup', role='assistant', content='Ответ продолжения'),
    ]
    store.curation_messages['run-subagent'] = [
        MemoryCurationMessage(run_id='run-subagent', role='user', content='Внутренняя задача'),
        MemoryCurationMessage(run_id='run-subagent', role='assistant', content='Результат'),
    ]

    runs = await store.list_runs_for_curation(
        user_id='u1',
        after_created_at=None,
        after_run_id='',
        upper_bound=_NOW,
        limit=10,
    )
    messages = await store.list_curation_messages(
        user_id='u1',
        run_ids=['run-visible', 'run-followup', 'run-subagent'],
    )
    store.curation_runs['u-hidden-only'] = [
        MemoryCurationRun(
            run_id='run-hidden-only',
            conversation_id='conv-hidden-only',
            created_at=_NOW,
            execution_class='subagent',
            conversation_kind=CONVERSATION_KIND_SUBAGENT,
        )
    ]
    due = await store.list_due_users(now=_NOW, due_before=_NOW, limit=10)

    assert [run.run_id for run in runs] == ['run-visible', 'run-followup']
    assert [(message.run_id, message.role, message.content) for message in messages] == [
        ('run-visible', 'user', 'Обычный вопрос'),
        ('run-visible', 'assistant', 'Обычный ответ'),
        ('run-followup', 'assistant', 'Ответ продолжения'),
    ]
    assert 'u1' in due
    assert 'u-hidden-only' not in due


async def test_skill_curation_store_filters_hidden_runs_and_system_origin_input() -> None:
    """In-memory куратор скиллов не считает служебный вход словами пользователя."""
    store = InMemorySkillCuratorStore()
    store.curation_runs['u1'] = [
        MemoryCurationRun(
            run_id='run-followup',
            conversation_id='conv-visible',
            created_at=_NOW,
            execution_class=SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP,
            conversation_kind=CONVERSATION_KIND_CHAT,
        ),
        MemoryCurationRun(
            run_id='run-subagent',
            conversation_id='conv-subagent',
            created_at=_NOW,
            execution_class='subagent',
            conversation_kind=CONVERSATION_KIND_SUBAGENT,
        ),
    ]
    store.curation_messages['u1'] = [
        MemoryCurationMessage(
            run_id='run-followup',
            role='user',
            content='Служебный вход продолжения',
            metadata={'origin': SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP},
        ),
        MemoryCurationMessage(run_id='run-followup', role='assistant', content='Ответ продолжения'),
        MemoryCurationMessage(run_id='run-subagent', role='user', content='Внутренняя задача'),
        MemoryCurationMessage(run_id='run-subagent', role='assistant', content='Результат'),
    ]

    runs = await store.list_runs_for_curation(
        user_id='u1',
        after_created_at=None,
        after_run_id='',
        upper_bound=_NOW,
        limit=10,
    )
    messages = await store.list_curation_messages(
        user_id='u1',
        run_ids=['run-followup', 'run-subagent'],
    )

    assert [run.run_id for run in runs] == ['run-followup']
    assert [(message.run_id, message.role, message.content) for message in messages] == [
        ('run-followup', 'assistant', 'Ответ продолжения'),
    ]


async def test_in_memory_run_list_excludes_background_and_system_classes() -> None:
    """Список запусков пользователя скрывает subagent и subagent_followup."""
    runs = InMemoryRunRepository()
    for run_id, execution_class in (
        ('run-interactive', 'interactive'),
        ('run-subagent', 'subagent'),
        ('run-followup', 'subagent_followup'),
    ):
        await runs.create(
            RunRecord(
                run_id=run_id,
                conversation_id='conv-1',
                thread_id='conv-1',
                user_id='u1',
                agent_id='assistant',
                execution_class=execution_class,
                status=RunStatus.COMPLETED,
                created_at=_NOW,
                updated_at=_NOW,
            )
        )

    visible = await runs.list_for_user(user_id='u1', limit=10)

    assert [run.run_id for run in visible] == ['run-interactive']
