"""Интеграционные тесты PostgreSQL: research-задачи и скрытые разговоры."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest

from src.application.conversations.deletion import DeleteConversationUseCase
from src.application.conversations.dto import (
    CONVERSATION_KIND_CHAT,
    CONVERSATION_KIND_RESEARCH,
    ConversationRecord,
    MessageRecord,
)
from src.application.conversations.sharing import CreateConversationShareUseCase
from src.application.errors import NotFoundError, VersionConflictError
from src.application.events import RunStatus
from src.application.runs.dto import RunRecord
from src.domain.research_task import RESEARCH_AGENT_ID, ResearchTask, ResearchTaskStatus
from src.infrastructure.persistence import (
    PostgresConversationReadModel,
    PostgresConversationRepository,
    PostgresConversationShareRepository,
    PostgresResearchTaskRepository,
    PostgresRunRepository,
)

pytestmark = pytest.mark.integration

_NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


async def _delete_user_data(dsn: str, user_id: str) -> None:
    """Удалить строки текущего прогона в порядке FK."""
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    try:
        await connection.execute('DELETE FROM app.research_tasks WHERE user_id = $1', user_id)
        await connection.execute('DELETE FROM app.runs WHERE user_id = $1', user_id)
        await connection.execute('DELETE FROM app.conversations WHERE user_id = $1', user_id)
    finally:
        await connection.close()


def _register_cleanup(registry: Any, user_id: str) -> None:
    """Удалить данные пользователя после теста."""

    async def _cleanup() -> None:
        await _delete_user_data(registry.dsn, user_id)

    registry.register(_cleanup)


def _task(task_id: str, *, user_id: str, conversation_id: str) -> ResearchTask:
    """Задача в `queued` для проверки порта."""
    return ResearchTask(
        research_task_id=task_id,
        user_id=user_id,
        title='Исследование рынка',
        question='Какие требования у ML-проектов?',
        agent_id=RESEARCH_AGENT_ID,
        status=ResearchTaskStatus.QUEUED,
        conversation_id=conversation_id,
        created_at=_NOW,
        updated_at=_NOW,
    )


async def _assert_overview(tasks: PostgresResearchTaskRepository, task: ResearchTask, stranger: str) -> None:
    """Сводка соединяет только принадлежащие владельцу задачи и запуски."""
    overview = await tasks.list_overview(user_id=task.user_id, limit=5)
    assert len(overview) == 1
    assert overview[0].title == task.title
    assert overview[0].run_status == RunStatus.ACCEPTED
    assert await tasks.list_overview(user_id=stranger, limit=5) == ()


def test_postgres_research_tasks_and_hidden_conversations(
    test_dsn: str,
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Research-задача живёт 1:1 с запуском, а скрытый разговор не виден чату."""
    ns = run_namespace
    owner = ns.user('research')
    stranger = ns.user('research-other')
    chat_id = ns.conversation('chat')
    research_conv = ns.conversation('hidden')
    run_id = ns.run('research')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            tasks = PostgresResearchTaskRepository(pool=pool)
            runs = PostgresRunRepository(pool=pool)
            conversations = PostgresConversationRepository(pool=pool)
            read_model = PostgresConversationReadModel(pool=pool)
            shares = PostgresConversationShareRepository(pool=pool)
            _register_cleanup(cleanup_registry, owner)
            _register_cleanup(cleanup_registry, stranger)

            await conversations.upsert(
                ConversationRecord(conversation_id=chat_id, user_id=owner, thread_id=chat_id, title='Чат'),
                now=_NOW,
            )
            await conversations.append(
                MessageRecord(
                    conversation_id=chat_id,
                    message_id=ns.name('chat-m'),
                    run_id=ns.run('chat'),
                    role='user',
                    content='Обычный вопрос',
                ),
                now=_NOW,
            )
            await conversations.upsert(
                ConversationRecord(
                    conversation_id=research_conv,
                    user_id=owner,
                    thread_id=research_conv,
                    title='Исследование',
                    conversation_kind=CONVERSATION_KIND_RESEARCH,
                ),
                now=_NOW,
            )
            await conversations.append(
                MessageRecord(
                    conversation_id=research_conv,
                    message_id=ns.name('research-m'),
                    run_id=run_id,
                    role='user',
                    content='Скрытый вопрос',
                ),
                now=_NOW,
            )
            await runs.create(
                RunRecord(
                    run_id=run_id,
                    conversation_id=research_conv,
                    thread_id=research_conv,
                    user_id=owner,
                    agent_id=RESEARCH_AGENT_ID,
                    status=RunStatus.ACCEPTED,
                    execution_class='research',
                    created_at=_NOW,
                    updated_at=_NOW,
                )
            )
            task = await tasks.create(_task(ns.name('task'), user_id=owner, conversation_id=research_conv))
            attached = await tasks.attach_run(
                research_task_id=task.research_task_id,
                run_id=run_id,
                conversation_id=research_conv,
                now=_NOW,
            )
            assert attached.run_id == run_id
            await _assert_overview(tasks, task, stranger)
            running = await tasks.save(
                replace(attached, status=ResearchTaskStatus.RUNNING, updated_at=_NOW),
                expected_status=ResearchTaskStatus.QUEUED,
            )
            failed = await tasks.save(
                replace(running, status=ResearchTaskStatus.FAILED, error_code='boom', updated_at=_NOW),
                expected_status=ResearchTaskStatus.RUNNING,
            )
            with pytest.raises(VersionConflictError):
                await tasks.save(
                    replace(failed, status=ResearchTaskStatus.COMPLETED, updated_at=_NOW),
                    expected_status=ResearchTaskStatus.FAILED,
                )
            assert [item.research_task_id for item in await tasks.list_for_user(user_id=owner, limit=10)] == [
                task.research_task_id
            ]
            assert await tasks.get_by_run_id(run_id) == failed
            assert await tasks.list_for_user(user_id=stranger, limit=10) == ()

            assert await conversations.get(research_conv) is None
            assert [item.conversation_id for item in await conversations.list_for_user(user_id=owner, limit=10)] == [
                chat_id
            ]
            assert await read_model.read_state(conversation_id=research_conv, actor_user_id=owner) is None
            assert [item.conversation_id for item in await read_model.list_conversations(user_id=owner, limit=10)] == [
                chat_id
            ]
            with pytest.raises(NotFoundError):
                await CreateConversationShareUseCase(conversations=conversations, shares=shares).execute(
                    user_id=owner,
                    conversation_id=research_conv,
                )
            outcome = await DeleteConversationUseCase(conversations=conversations, runs=runs).execute(
                user_id=owner,
                conversation_id=research_conv,
            )
            assert outcome.deleted is False
            assert outcome.already_deleted is False
            visible_chat = await conversations.get(chat_id)
            assert visible_chat is not None
            assert visible_chat.conversation_kind == CONVERSATION_KIND_CHAT
        finally:
            await pool.close()

    selector_run(_scenario())
