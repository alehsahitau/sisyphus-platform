"""In-memory read-модель разговора для unit-контейнера и тестов.

Повторяет контракт `ConversationReadModelPort` без SQL: state/snapshot/list/
search собираются из тех же in-memory портов, что и запись. Снимок не
транзакционен, но unit-контур детерминирован и однопоточен; согласованность SQL
доказывает интеграционный тест.
"""

from __future__ import annotations

import re
from datetime import UTC
from typing import TYPE_CHECKING

from src.application.approvals.dto import ProposalStatus
from src.application.conversations.dto import (
    SEARCH_CONVERSATION_KINDS,
    ConversationState,
    ConversationSummary,
    RunRef,
    SessionSearchHit,
)
from src.application.conversations.read_models import ConversationSnapshot
from src.application.subagent_tasks.common import BACKGROUND_TASKS_WINDOW, background_tasks_revision
from src.domain.subagent_task import DELIVERABLE_SUBAGENT_TASK_STATUSES, SubagentTaskStatus

if TYPE_CHECKING:
    from src.application.approvals.dto import Proposal
    from src.application.approvals.ports import ProposalRepositoryPort
    from src.application.runs.dto import RunEventRecord, RunRecord
    from src.application.runs.ports import RunEventStorePort, RunMessageQueuePort, RunRepositoryPort
    from src.application.subagent_tasks.ports import SubagentTaskRepositoryPort
    from tests.support.storage.conversations_history_store import InMemoryConversationRepository

__all__ = ['InMemoryConversationReadModel']


def _like_pattern_to_regex(pattern: str) -> re.Pattern[str]:
    """Перевести LIKE-шаблон с `ESCAPE '\\'` в regex для in-memory двойника."""
    parts = ['^']
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == '\\' and index + 1 < len(pattern):
            parts.append(re.escape(pattern[index + 1]))
            index += 2
            continue
        if char == '%':
            parts.append('.*')
        elif char == '_':
            parts.append('.')
        else:
            parts.append(re.escape(char))
        index += 1
    parts.append('$')
    return re.compile(''.join(parts), re.IGNORECASE | re.DOTALL)


class InMemoryConversationReadModel:
    """Read-модель разговора в памяти процесса."""

    def __init__(
        self,
        *,
        conversations: InMemoryConversationRepository,
        runs: RunRepositoryPort,
        proposals: ProposalRepositoryPort,
        events: RunEventStorePort,
        run_messages: RunMessageQueuePort,
        subagent_tasks: SubagentTaskRepositoryPort | None = None,
    ) -> None:
        """Сохранить порты, из которых собираются части снимка."""
        self._conversations = conversations
        self._runs = runs
        self._proposals = proposals
        self._events = events
        self._run_messages = run_messages
        self._subagent_tasks = subagent_tasks

    async def list_conversations(self, *, user_id: str, limit: int) -> tuple[ConversationSummary, ...]:
        """Вернуть строки списка разговоров с `last_message_seq`."""
        records = await self._conversations.list_for_user(user_id=user_id, limit=limit)
        summaries: list[ConversationSummary] = []
        for record in records:
            summaries.append(
                ConversationSummary(
                    conversation_id=record.conversation_id,
                    title=record.title,
                    agent_id=record.agent_id,
                    created_at=record.created_at,
                    updated_at=record.updated_at,
                    last_message_seq=await self._conversations.last_message_seq(record.conversation_id),
                )
            )
        return tuple(summaries)

    async def search_conversations_by_title(
        self,
        *,
        user_id: str,
        title_pattern: str,
        limit: int,
    ) -> tuple[SessionSearchHit, ...]:
        """Найти живые разговоры владельца по заголовку как SQL ILIKE (chat и research)."""
        matcher = _like_pattern_to_regex(title_pattern)
        records = await self._conversations.list_all_for_user(user_id=user_id)
        visible = [
            record for record in records if not await self._conversations.is_speculative_hidden(record.conversation_id)
        ]
        hits = [
            SessionSearchHit(
                conversation_id=record.conversation_id,
                title=record.title,
                updated_at=record.updated_at,
                conversation_kind=record.conversation_kind,
            )
            for record in visible
            if record.conversation_kind in SEARCH_CONVERSATION_KINDS and matcher.match(record.title) is not None
        ]
        hits.sort(
            key=lambda hit: (
                hit.updated_at.timestamp() if hit.updated_at else float('-inf'),
                hit.conversation_id,
            ),
            reverse=True,
        )
        return tuple(hits[: max(0, limit)])

    async def read_state(self, *, conversation_id: str, actor_user_id: str) -> ConversationState | None:
        """Собрать состояние; чужой/удалённый разговор — `None`."""
        conversation = await self._conversations.get(conversation_id)
        if conversation is None or conversation.user_id != actor_user_id:
            return None
        active = await self._owned_run(await self._runs.find_active_by_conversation(conversation_id), actor_user_id)
        latest = await self._owned_run(await self._runs.find_latest_by_conversation(conversation_id), actor_user_id)
        pending_ids: tuple[str, ...] = ()
        queue_count = 0
        if active is not None:
            pending_ids = await self._pending_ids(active.run_id)
            queue_count = await self._run_messages.count_pending(active.run_id)
        tasks = (
            await self._subagent_tasks.list_for_conversation(
                user_id=actor_user_id,
                parent_conversation_id=conversation_id,
                limit=BACKGROUND_TASKS_WINDOW,
            )
            if self._subagent_tasks is not None
            else ()
        )
        active_tasks = sum(1 for task in tasks if task.status is SubagentTaskStatus.ACTIVE)
        undelivered = sum(
            1
            for task in tasks
            if task.status in DELIVERABLE_SUBAGENT_TASK_STATUSES and task.delivered_generation < task.settled_generation
        )
        updated = [task.updated_at for task in tasks if task.updated_at is not None]
        if any(value.tzinfo is None for value in updated) and any(value.tzinfo is not None for value in updated):
            updated = [
                value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC) for value in updated
            ]
        revision = background_tasks_revision(
            count=len(tasks),
            active=active_tasks,
            undelivered=undelivered,
            updated_at=max(updated) if updated else None,
        )
        return ConversationState(
            conversation_id=conversation_id,
            message_seq=await self._conversations.last_message_seq(conversation_id),
            updated_at=conversation.updated_at,
            deleted=False,
            active_run=_run_ref(active),
            latest_run=_run_ref(latest),
            pending_proposal_ids=pending_ids,
            queue_count=queue_count,
            background_tasks_active=active_tasks,
            background_tasks_undelivered=undelivered,
            background_tasks_revision=revision,
        )

    async def read_snapshot(
        self,
        *,
        conversation_id: str,
        actor_user_id: str,
        message_limit: int,
        event_limit: int,
        after_seq: int,
    ) -> ConversationSnapshot | None:
        """Собрать снимок разговора из in-memory портов."""
        conversation = await self._conversations.get(conversation_id)
        if conversation is None or conversation.user_id != actor_user_id:
            return None
        message_seq = await self._conversations.last_message_seq(conversation_id)
        fetched = await self._conversations.list_messages(conversation_id, limit=message_limit + 1)
        has_more = len(fetched) > message_limit
        messages = fetched[-message_limit:] if has_more else fetched
        next_before_seq = messages[0].seq if has_more and messages else None
        fork_record = await self._conversations.get_fork(conversation_id)
        active = await self._owned_run(await self._runs.find_active_by_conversation(conversation_id), actor_user_id)
        latest = await self._owned_run(await self._runs.find_latest_by_conversation(conversation_id), actor_user_id)
        events: tuple[RunEventRecord, ...] = ()
        pending: tuple[Proposal, ...] = ()
        queue_count = 0
        if active is not None:
            events = tuple(await self._events.list_after(run_id=active.run_id, after_seq=after_seq, limit=event_limit))
            pending = await self._pending(active.run_id)
            queue_count = await self._run_messages.count_pending(active.run_id)
        next_seq = events[-1].seq if events else after_seq
        return ConversationSnapshot(
            conversation=conversation,
            messages=tuple(messages),
            has_more_messages=has_more,
            next_before_seq=next_before_seq,
            message_seq=message_seq,
            active_run=active,
            latest_run=latest,
            events=events,
            next_seq=next_seq,
            pending_proposals=pending,
            queue_count=queue_count,
            fork=fork_record.to_view() if fork_record is not None else None,
        )

    async def _owned_run(self, run: RunRecord | None, actor_user_id: str) -> RunRecord | None:
        """Оставить запуск, только если он принадлежит владельцу разговора."""
        if run is None or run.user_id != actor_user_id:
            return None
        return run

    async def _pending(self, run_id: str) -> tuple[Proposal, ...]:
        """Pending-предложения запуска в порядке `action_index, proposal_id`."""
        proposals = await self._proposals.list_by_run(run_id=run_id)
        pending = [item for item in proposals if item.status is ProposalStatus.PENDING]
        pending.sort(key=lambda item: (item.action_index, item.proposal_id))
        return tuple(pending)

    async def _pending_ids(self, run_id: str) -> tuple[str, ...]:
        """Идентификаторы pending-предложений в том же порядке."""
        return tuple(item.proposal_id for item in await self._pending(run_id))


def _run_ref(run: RunRecord | None) -> RunRef | None:
    """Свернуть запись запуска в ссылку `run_id + status`."""
    if run is None:
        return None
    return RunRef(run_id=run.run_id, status=run.status)
