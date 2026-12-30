"""Integration: compiled graph + PostgreSQL checkpointer + durable continuation.

Сценарий: родитель запускает фоновую задачу, завершается; дочерний запуск
закрывается и пробуждает родителя; continuation-запуск получает результат через
`DurableSubAgentMiddleware` и даёт один финальный ответ. Задача, запуски и
история живут в PostgreSQL; состояние `subagent_deliveries` читается из
настоящего `AsyncPostgresSaver`.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from langchain_core.messages import AIMessage
from psycopg import AsyncConnection

from src.agent_core.agents import (
    AgentCapabilities,
    AgentRuntimeConfig,
    AgentSpec,
    AsyncSubAgentSpec,
    MiddlewareDependencies,
    build_agent,
)
from src.agent_core.persistence import PersistenceConfig, init_persistence_with_fallback
from src.application.conversations.dto import ConversationRecord
from src.application.conversations.history import ConversationHistoryService
from src.application.events import EventKind, RunStatus
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.dto import RunEventRecord
from src.application.runs.lifecycle import CancelRunUseCase
from src.application.subagent_tasks.cancel import CancelSubagentTaskUseCase
from src.application.subagent_tasks.dispatch import DispatchPendingGenerationUseCase
from src.application.subagent_tasks.queries import (
    GetSubagentTaskQuery,
    GetSubagentTaskResultQuery,
    ListSubagentTasksQuery,
)
from src.application.subagent_tasks.settings import SubagentTaskSettings
from src.application.subagent_tasks.settle import SettleSubagentTaskUseCase
from src.application.subagent_tasks.start import StartSubagentTaskUseCase
from src.application.subagent_tasks.terminal_hook import SubagentTaskProgressService
from src.application.subagent_tasks.update import UpdateSubagentTaskUseCase
from src.application.subagent_tasks.wake import WakeParentUseCase
from src.infrastructure.agent_runtime.subagent_tasks import (
    DurableSubagentTaskAdapter,
    RunContext,
    subagent_run_context_scope,
)
from src.infrastructure.persistence import (
    PostgresConversationRepository,
    PostgresProposalRepository,
    PostgresRunEventStore,
    PostgresRunFinalizer,
    PostgresRunRepository,
    PostgresSubagentTaskRepository,
    PostgresTurnAcceptUnitOfWork,
)
from src.infrastructure.persistence.subagent_tasks.checkpoint import CheckpointParentDeliveryAdapter
from tests.unit.agent_core._fakes import ScriptedStreamingModel

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from psycopg_pool import AsyncConnectionPool

_NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)


def _register_cleanup(registry: Any, ns: Any, *, user_id: str, conversation_id: str) -> None:
    """Удалить объекты namespace и checkpoint родителя после теста."""

    async def _cleanup() -> None:
        connection = await AsyncConnection.connect(registry.dsn, autocommit=True)
        try:
            async with connection.cursor() as cur:
                for table in ('checkpoint_writes', 'checkpoint_blobs', 'checkpoints'):
                    await cur.execute(
                        f'DELETE FROM langgraph.{table} WHERE thread_id = %s',  # noqa: S608 - таблица из литералов
                        (conversation_id,),
                    )
                await cur.execute('DELETE FROM app.subagent_tasks WHERE user_id = %s', (user_id,))
                await cur.execute('DELETE FROM app.runs WHERE user_id = %s', (user_id,))
                await cur.execute('DELETE FROM app.conversations WHERE user_id = %s', (user_id,))
                await cur.execute('DELETE FROM app.users WHERE user_id = %s', (user_id,))
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _execute(pool: AsyncConnectionPool[Any], sql: str, params: tuple[Any, ...]) -> None:
    """Выполнить SQL на пуле."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(sql, params)


async def _terminal_event(
    coordinator: RunCoordinator,
    *,
    run_id: str,
    final_text: str,
) -> RunEventRecord:
    """Собрать терминальное событие запуска с финальным текстом."""
    seq = await coordinator.last_seq(run_id) + 1
    return RunEventRecord(
        run_id=run_id,
        seq=seq,
        event_id=f'evt-{run_id}-{seq}',
        kind=EventKind.RUN_TERMINAL,
        payload={'status': RunStatus.COMPLETED.value, 'final_text': final_text},
    )


def test_compiled_graph_continuation_with_postgres_checkpointer(  # noqa: PLR0915 - линейный сценарий
    test_dsn: str,
    run_namespace: Any,
    pg_pool_factory: Callable[..., Awaitable[AsyncConnectionPool[Any]]],
    cleanup_registry: Any,
    selector_run: Callable[[Any], Any],
) -> None:
    """Старт → родитель завершён → worker → continuation → один ответ."""
    ns = run_namespace
    user = ns.user('a')
    parent_conv = ns.conversation('parent')
    parent_run_id = ns.run('parent')

    async def _scenario() -> dict[str, Any]:  # noqa: PLR0915 - линейный сценарий
        persistence = await init_persistence_with_fallback(config=PersistenceConfig.load(dsn=test_dsn))
        pool = await pg_pool_factory(max_size=4)
        try:
            await _execute(
                pool,
                'INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash) '
                "VALUES (%s, %s, 'user', 'registered', 'x') ON CONFLICT (user_id) DO NOTHING",
                (user, f'{ns.token}-a'),
            )
            _register_cleanup(cleanup_registry, ns, user_id=user, conversation_id=parent_conv)
            conversations = PostgresConversationRepository(pool=pool)
            runs = PostgresRunRepository(pool=pool)
            events = PostgresRunEventStore(pool=pool)
            finalizer = PostgresRunFinalizer(pool=pool)
            tasks = PostgresSubagentTaskRepository(pool=pool)
            proposals = PostgresProposalRepository(pool=pool)
            uow = PostgresTurnAcceptUnitOfWork(pool=pool, runs=runs)
            coordinator = RunCoordinator(
                runs=runs,
                events=events,
                clock=lambda: _NOW,
                lease_seconds=30.0,
                finalizer=finalizer,
            )
            history = ConversationHistoryService(conversations=conversations, clock=lambda: _NOW)
            settings = SubagentTaskSettings(enabled=True, auto_wake=True)
            dispatch = DispatchPendingGenerationUseCase(
                unit_of_work=uow,
                runs=coordinator,
                subagent_tasks=tasks,
                history=history,
                settings=settings,
                clock=lambda: _NOW,
            )
            wake = WakeParentUseCase(
                unit_of_work=uow,
                runs=coordinator,
                subagent_tasks=tasks,
                conversations=conversations,
                settings=settings,
                parent_deliveries=CheckpointParentDeliveryAdapter(
                    checkpointer=persistence.checkpointer,
                    conversations=conversations,
                ),
                history=history,
                clock=lambda: _NOW,
            )
            cancel_run = CancelRunUseCase(runs=coordinator, proposals=proposals, clock=lambda: _NOW)
            settle = SettleSubagentTaskUseCase(
                subagent_tasks=tasks,
                runs=runs,
                dispatch=dispatch,
                wake=wake,
                conversations=conversations,
                events=events,
                cancel_run=cancel_run,
                clock=lambda: _NOW,
            )
            cancel_task = CancelSubagentTaskUseCase(
                unit_of_work=uow,
                subagent_tasks=tasks,
                cancel_run=cancel_run,
                settle=settle,
                clock=lambda: _NOW,
            )
            start = StartSubagentTaskUseCase(
                unit_of_work=uow,
                runs=coordinator,
                dispatch=dispatch,
                subagent_tasks=tasks,
                history=history,
                settings=settings,
                clock=lambda: _NOW,
            )
            update = UpdateSubagentTaskUseCase(
                unit_of_work=uow,
                dispatch=dispatch,
                subagent_tasks=tasks,
                cancel_run=cancel_run,
                settings=settings,
                clock=lambda: _NOW,
            )
            adapter = DurableSubagentTaskAdapter(
                start=start,
                update=update,
                cancel=cancel_task,
                list_query=ListSubagentTasksQuery(subagent_tasks=tasks, runs=runs),
                get_query=GetSubagentTaskQuery(
                    subagent_tasks=tasks,
                    conversations=conversations,
                    runs=runs,
                    events=events,
                    settings=settings,
                ),
                result_query=GetSubagentTaskResultQuery(
                    subagent_tasks=tasks,
                    conversations=conversations,
                    runs=runs,
                    events=events,
                    settings=settings,
                ),
                tasks=tasks,
                clock=lambda: _NOW,
            )
            progress = SubagentTaskProgressService(settle=settle, subagent_tasks=tasks)

            await conversations.upsert(
                ConversationRecord(
                    conversation_id=parent_conv,
                    user_id=user,
                    thread_id=parent_conv,
                    agent_id='parent',
                    title='',
                    created_at=_NOW,
                    updated_at=_NOW,
                ),
                now=_NOW,
            )
            await coordinator.accept(
                conversation_id=parent_conv,
                thread_id=parent_conv,
                user_id=user,
                agent_id='parent',
                idempotency_key=ns.name('parent-key'),
                run_id=parent_run_id,
                prompt='Сделай анализ',
                fingerprint='fp-parent',
            )
            parent_claimed = await coordinator.claim(parent_run_id, worker_id='worker-1')
            assert parent_claimed is not None

            worker = AsyncSubAgentSpec(
                name='subagent.data_analyst',
                description='Аналитик табличных данных.',
                system_prompt='Ты аналитик.',
                capabilities=AgentCapabilities(
                    todo_list=False,
                    filesystem_mode='none',
                    allow_user_mcp=False,
                ),
            )
            parent = AgentSpec(
                name='parent',
                system_prompt='Ты родитель.',
                capabilities=AgentCapabilities(
                    todo_list=False,
                    filesystem_mode='none',
                    allow_user_mcp=False,
                    async_subagents=(worker,),
                ),
            )
            model = ScriptedStreamingModel(
                parent_script=[
                    AIMessage(
                        content='',
                        tool_calls=[
                            {
                                'name': 'start_async_task',
                                'args': {'description': 'Собери сводку', 'subagent_type': 'data_analyst'},
                                'id': 'call-1',
                                'type': 'tool_call',
                            }
                        ],
                    ),
                    AIMessage(content='Запустил задачу.'),
                    AIMessage(content='Итог: Результат анализа'),
                ]
            )
            handle = await build_agent(
                parent,
                config=AgentRuntimeConfig(checkpoint_durability='sync'),
                model=model,
                deps=MiddlewareDependencies(subagent_tasks=adapter),
                checkpointer=persistence.checkpointer,
                tracing=False,
            )

            with subagent_run_context_scope(
                RunContext(
                    user_id=user,
                    conversation_id=parent_conv,
                    run_id=parent_run_id,
                    worker_id='worker-1',
                    attempt=parent_claimed.attempt,
                )
            ):
                first = await handle.ainvoke(
                    'Сделай анализ',
                    thread_id=parent_conv,
                    user_id=user,
                    run_id=parent_run_id,
                )
            assert first['messages'][-1].content == 'Запустил задачу.'
            await coordinator.finalize(
                parent_run_id,
                status=RunStatus.COMPLETED,
                event=await _terminal_event(coordinator, run_id=parent_run_id, final_text='Запустил задачу.'),
                worker_id='worker-1',
                attempt=parent_claimed.attempt,
            )

            listed = await tasks.list_for_conversation(
                user_id=user,
                parent_conversation_id=parent_conv,
            )
            assert len(listed) == 1
            task = listed[0]
            task_input = await tasks.get_input(task.task_id, task.generation)
            assert task_input is not None
            assert task_input.run_id
            child_run_id = task_input.run_id
            child_claimed = await coordinator.claim(child_run_id, worker_id='worker-1')
            assert child_claimed is not None
            child_final = await coordinator.finalize(
                child_run_id,
                status=RunStatus.COMPLETED,
                event=await _terminal_event(coordinator, run_id=child_run_id, final_text='Результат анализа'),
                worker_id='worker-1',
                attempt=child_claimed.attempt,
            )
            await progress.on_run_terminal(child_final)

            latest = await runs.find_active_by_conversation(parent_conv)
            assert latest is not None
            assert latest.execution_class == 'subagent_followup'
            wake_run_id = latest.run_id
            wake_claimed = await coordinator.claim(wake_run_id, worker_id='worker-1')
            assert wake_claimed is not None
            prompt = await coordinator.input_for(wake_run_id)
            assert prompt

            with subagent_run_context_scope(
                RunContext(
                    user_id=user,
                    conversation_id=parent_conv,
                    run_id=wake_run_id,
                    worker_id='worker-1',
                    attempt=wake_claimed.attempt,
                )
            ):
                continuation = await handle.ainvoke(
                    prompt,
                    thread_id=parent_conv,
                    user_id=user,
                    run_id=wake_run_id,
                )
            await coordinator.finalize(
                wake_run_id,
                status=RunStatus.COMPLETED,
                event=await _terminal_event(coordinator, run_id=wake_run_id, final_text='Итог: Результат анализа'),
                worker_id='worker-1',
                attempt=wake_claimed.attempt,
            )

            stored = await tasks.get(task.task_id)
            assert stored is not None
            checkpoint_deliveries = await CheckpointParentDeliveryAdapter(
                checkpointer=persistence.checkpointer,
                conversations=conversations,
            ).deliveries(user_id=user, conversation_id=parent_conv)
            return {
                'deliveries': continuation.get('subagent_deliveries'),
                'final': continuation['messages'][-1].content,
                'message_ids': [getattr(message, 'id', None) for message in continuation['messages']],
                'delivered_generation': stored.delivered_generation,
                'checkpoint_deliveries': dict(checkpoint_deliveries),
                'task_id': task.task_id,
                'wake_execution_class': latest.execution_class,
                'model_calls': len(model.calls),
            }
        finally:
            await pool.close()
            await persistence.aclose()

    result = selector_run(_scenario())

    assert result['deliveries'] == {result['task_id']: 1}
    assert result['final'] == 'Итог: Результат анализа'
    assert f'subagent:{result["task_id"]}:1' in result['message_ids']
    assert result['delivered_generation'] == 1
    assert result['checkpoint_deliveries'] == {result['task_id']: 1}
    assert result['wake_execution_class'] == 'subagent_followup'
    assert result['model_calls'] == 3
