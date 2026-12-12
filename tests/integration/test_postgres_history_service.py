"""История разговоров: service, ACL и accept/worker на PostgreSQL."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import asyncpg
import pytest

from src.agent_core.agents import AgentCapabilities, AgentSpec
from src.agent_core.registry import AgentRegistry
from src.application.conversations.history import ConversationHistoryService
from src.application.conversations.queries import GetConversationPageQuery, ListConversationsQuery
from src.application.errors import ForbiddenError
from src.application.events import EventKind, RunStatus, RuntimeEvent
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.turn import AcceptTurnUseCase
from src.application.runs.worker import RunWorker
from src.application.shared.dto import SubmitTurnCommand
from src.infrastructure.persistence import (
    PostgresConversationRepository,
    PostgresRunEventStore,
    PostgresRunFinalizer,
    PostgresRunRepository,
    PostgresTurnAcceptUnitOfWork,
)

_AGENT = 'assistant'
_NOW = datetime(2026, 10, 29, 10, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, prefix: str) -> None:
    """Удалить runs и разговоры текущего namespace (сообщения — каскадом)."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.runs WHERE user_id LIKE $1', f'{prefix}%')
            await connection.execute('DELETE FROM app.conversations WHERE conversation_id LIKE $1', f'{prefix}%')
        finally:
            await connection.close()

    registry.register(_cleanup)


def _spec() -> AgentSpec:
    return AgentSpec(
        name=_AGENT,
        system_prompt='x',
        provider='ollama',
        capabilities=AgentCapabilities(todo_list=False, summarization=False, filesystem_mode='none'),
    )


def _selection() -> ResolveAgentSelectionUseCase:
    registry = AgentRegistry()
    registry.register(_spec())
    return ResolveAgentSelectionUseCase(registry=registry)


class _Executor:
    """Исполнитель с фиксированным сценарием событий."""

    def __init__(self, events: list[RuntimeEvent]) -> None:
        self._events = events

    async def stream(self, request: Any) -> Any:
        del request
        for event in self._events:
            yield event

    async def resume(self, request: Any) -> Any:
        del request
        for event in self._events:
            yield event


def _command(*, prefix: str, prompt: str = 'Покажи мой профиль') -> SubmitTurnCommand:
    return SubmitTurnCommand(
        user_id=f'{prefix}user',
        user_role='user',
        conversation_id=f'{prefix}conv',
        thread_id=f'{prefix}conv',
        prompt=prompt,
        modes={'agent': _AGENT},
    )


def _build(
    pool: Any,
) -> tuple[ConversationHistoryService, PostgresConversationRepository, RunCoordinator, PostgresTurnAcceptUnitOfWork]:
    """Собрать PG-историю, координатор и транзакцию приёма на одном пуле."""
    conversations = PostgresConversationRepository(pool=pool)
    history = ConversationHistoryService(conversations=conversations, clock=lambda: _NOW)
    runs = PostgresRunRepository(pool=pool)
    events = PostgresRunEventStore(pool=pool)
    coordinator = RunCoordinator(
        runs=runs,
        events=events,
        clock=lambda: _NOW,
        finalizer=PostgresRunFinalizer(pool=pool),
    )
    return history, conversations, coordinator, PostgresTurnAcceptUnitOfWork(pool=pool, runs=runs)


def test_history_service_roundtrip_acl_and_caveat_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Дедупликация, ACL, статусы финального ответа и caveat на PostgreSQL."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, prefix)

    async def _scenario() -> tuple[list[str], list[int], str, str, list[str], str, str, str]:
        pool = await pg_pool_factory(max_size=2)
        try:
            history, conversations, _, _ = _build(pool)
            await history.record_user_message(
                conversation_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                thread_id=f'{prefix}conv',
                agent_id=_AGENT,
                run_id=f'{prefix}run-1',
                content='Покажи профиль',
            )
            await history.record_user_message(
                conversation_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                thread_id=f'{prefix}conv',
                agent_id=_AGENT,
                run_id=f'{prefix}run-1',
                content='Другой текст',
            )
            await history.record_assistant_message(
                conversation_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                thread_id=f'{prefix}conv',
                agent_id=_AGENT,
                run_id=f'{prefix}run-1',
                content='Вот профиль',
            )
            assert await history.record_final_reply(
                conversation_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                thread_id=f'{prefix}conv',
                agent_id=_AGENT,
                run_id=f'{prefix}run-2',
                payload={'status': 'failed', 'final_text': 'не сохранять'},
            )
            assert await history.record_final_reply(
                conversation_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                thread_id=f'{prefix}conv',
                agent_id=_AGENT,
                run_id=f'{prefix}run-2',
                payload={
                    'status': 'degraded',
                    'final_text': 'частичный',
                    'answer_caveat': 'Не удалось проверить: вакансия.',
                },
            )
            assert await history.record_final_reply(
                conversation_id=f'{prefix}conv',
                user_id=f'{prefix}user',
                thread_id=f'{prefix}conv',
                agent_id=_AGENT,
                run_id=f'{prefix}run-2',
                payload={'status': 'completed', 'final_text': 'повтор'},
            )
            with pytest.raises(ForbiddenError):
                await history.record_user_message(
                    conversation_id=f'{prefix}conv',
                    user_id='other-user',
                    thread_id=f'{prefix}conv',
                    agent_id=_AGENT,
                    run_id=f'{prefix}foreign',
                    content='Чужой вопрос',
                )
            await history.record_user_message(
                conversation_id=f'{prefix}conv-2',
                user_id=f'{prefix}user',
                thread_id=f'{prefix}conv-2',
                agent_id='agent-a',
                run_id=f'{prefix}run-3',
                content='Первый вопрос',
            )
            await history.record_user_message(
                conversation_id=f'{prefix}conv-2',
                user_id=f'{prefix}user',
                thread_id=f'{prefix}conv-2',
                agent_id='agent-b',
                run_id=f'{prefix}run-4',
                content='Второй вопрос',
            )
            await history.record_final_reply(
                conversation_id=f'{prefix}conv-3',
                user_id=f'{prefix}user',
                thread_id=f'{prefix}conv-3',
                agent_id=_AGENT,
                run_id=f'{prefix}run-5',
                payload={'status': 'completed', 'final_text': 'готово'},
            )
            clean = await conversations.list_messages(f'{prefix}conv-3', limit=10)
            clean_caveat = clean[-1].caveat
            second = await conversations.get(f'{prefix}conv-2')
            all_messages = await conversations.list_messages(f'{prefix}conv', limit=10)
            roles: list[str] = [item.role for item in all_messages]
            seqs = [item.seq for item in all_messages]
            caveat = all_messages[-1].caveat

            listed = await ListConversationsQuery(conversations=conversations).execute(user_id=f'{prefix}user')
            page = await GetConversationPageQuery(conversations=conversations).execute(
                user_id=f'{prefix}user',
                conversation_id=f'{prefix}conv',
            )
            with pytest.raises(ForbiddenError):
                await GetConversationPageQuery(conversations=conversations).execute(
                    user_id='other-user',
                    conversation_id=f'{prefix}conv',
                )
            return (
                roles,
                seqs,
                caveat,
                page.messages[0].content,
                [item.conversation_id for item in listed],
                second.title if second is not None else 'missing',
                second.agent_id if second is not None else 'missing',
                clean_caveat,
            )
        finally:
            await pool.close()

    roles, seqs, caveat, first_content, listed, second_title, second_agent, clean_caveat = selector_run(_scenario())

    assert roles == ['user', 'assistant', 'assistant']
    assert seqs == sorted(seqs)
    assert caveat == 'Не удалось проверить: вакансия.'
    assert first_content == 'Покажи профиль'
    assert set(listed) == {f'{prefix}conv', f'{prefix}conv-2', f'{prefix}conv-3'}
    assert second_title == 'Первый вопрос'
    assert second_agent == 'agent-b'
    assert clean_caveat == ''


def test_accept_and_worker_write_history_on_postgres(
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Accept пишет вопрос, worker — ответ; seq не переворачивается."""
    ns = run_namespace
    prefix = ns.name('')
    _register_cleanup(cleanup_registry, prefix)

    async def _scenario() -> tuple[list[tuple[str, str]], list[int], str]:
        pool = await pg_pool_factory(max_size=2)
        try:
            history, conversations, coordinator, uow = _build(pool)
            acceptor = AcceptTurnUseCase(
                selection=_selection(),
                runs=coordinator,
                execution_mode='worker',
                unit_of_work=uow,
                history=history,
            )
            record = await acceptor.execute(_command(prefix=prefix))
            worker = RunWorker(
                runs=coordinator,
                executor=_Executor(
                    [
                        RuntimeEvent(EventKind.MESSAGE_FINAL, {'text': 'Вот профиль'}),
                        RuntimeEvent(EventKind.RUN_TERMINAL, {'status': RunStatus.COMPLETED.value}),
                    ]
                ),
                resumer=_Executor([]),
                worker_id='worker-a',
                history=history,
            )
            await worker.tick()
            messages = await conversations.list_messages(f'{prefix}conv', limit=10)
            stored = await coordinator.get(record.run_id)
            return (
                [(item.role, item.content) for item in messages],
                [item.seq for item in messages],
                stored.status.value if stored is not None else 'missing',
            )
        finally:
            await pool.close()

    messages, seqs, run_status = selector_run(_scenario())

    assert messages == [('user', 'Покажи мой профиль'), ('assistant', 'Вот профиль')]
    assert seqs == sorted(seqs)
    assert run_status == RunStatus.COMPLETED.value
