"""Адаптер исполнения хода поверх `AgentRegistry` (`RunExecutorPort` + `RunResumerPort`).

Почему в `infrastructure`, а не в `agent_core`: адаптер знает и про рантайм
(`AgentHandle`, исключения LangGraph), и про контракт событий прикладного слоя.
`infrastructure` может зависеть от обоих, поэтому `application` остаётся чистым,
а `agent_core` не зависит от DTO прикладного слоя; composition root только
собирает адаптер.

Durable HITL: при `interrupt()` адаптер не просто отдаёт `awaiting_decision`, а создаёт
durable-предложение через `ProposalService` (before/base_version считает сервер) и сообщает
UI только идентификаторы. Возобновление — `resume()` через `Command(resume=...)`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from time import perf_counter
from typing import TYPE_CHECKING, Any

from langchain_core.messages import HumanMessage
from langgraph.errors import GraphBubbleUp, GraphDrained, GraphInterrupt, GraphRecursionError
from langgraph.types import Command

from src.agent_core.agent_tracing import trace_context
from src.agent_core.agents.middlewares.attempts import AttemptRecorder, bind_recorder, reset_recorder
from src.agent_core.agents.middlewares.compaction_control import consume_compaction_result, reset_compaction_result
from src.agent_core.agents.middlewares.degraded import mark_degraded, reset_degraded
from src.agent_core.agents.middlewares.loop_guard import reset_loop_guard
from src.agent_core.agents.middlewares.pre_action_review import match_review_record
from src.agent_core.agents.settings import checkpoint_durability_of
from src.agent_core.agents.usage_ledger import bind_usage_ledger, reset_usage_ledger
from src.agent_core.mcp.run_context import run_credential_scope
from src.application.events import (
    ApprovalRequestedPayload,
    EventKind,
    RunStatus,
    RuntimeEvent,
)
from src.infrastructure.agent_runtime.budget import _default_price_resolver
from src.infrastructure.agent_runtime.citation_payloads import final_citations
from src.infrastructure.agent_runtime.context_snapshot import prepare_manual_compaction_turn, summary_usage_scope
from src.infrastructure.agent_runtime.executor_stream import fatal_pump_error
from src.infrastructure.agent_runtime.executor_support import (
    gearshift_configurable,
    prompt_with_memory,
    redacted_event,
    resume_memory_message,
    run_secret_scope,
)
from src.infrastructure.agent_runtime.executor_workspace import ExecutorWorkspace, sandbox_unavailable_event
from src.infrastructure.agent_runtime.fork_context import ForkContextProvider, build_run_graph_input
from src.infrastructure.agent_runtime.projection import (
    _ProjectionAccumulator,
    _pump_graph_stream,
    turn_marker_id,
)
from src.infrastructure.agent_runtime.stream_helpers import (
    _batch_failure_events,
    _batch_id,
    _interrupt_actions,
    _interrupt_count,
    _set_span_error,
    _set_span_status,
    _split_stream_chunk,
    _terminal_failed_event,
)
from src.infrastructure.agent_runtime.terminal_sequence import terminal_sequence
from src.infrastructure.agent_runtime.usage import UsageLedger
from src.infrastructure.logging import get_logger, masked_error_detail
from src.infrastructure.sandbox.contracts import SandboxUnavailableError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

    from langchain_core.runnables import RunnableConfig
    from langgraph.types import StreamMode

    from src.agent_core.models.settings import ModelPricingSection
    from src.agent_core.registry import AgentRegistry
    from src.application.approvals.proposal_service import ProposalService
    from src.application.citations import CitationVerifierPort
    from src.application.secrets.service import UserSecretsService
    from src.application.shared.dto import RunRequest
    from src.application.shared.ports import ResumeRequest
    from src.infrastructure.agent_runtime.task_workspace import (
        SubagentTaskScopeResolverPort,
        WorkspaceBinding,
    )
    from src.infrastructure.sandbox.workspace_guard import WorkspaceWriteGuardPort

    #: Резолвер тарифа модели для расчёта стоимости запуска.
    type PriceResolver = Callable[[str | None, str], ModelPricingSection | None]

_log = get_logger(__name__)

#: Режимы стриминга LangGraph: дельты, обновления узлов (там публикуется interrupt) и снимки.
_STREAM_MODES: tuple[StreamMode, ...] = ('messages', 'updates', 'values')

#: Оговорка к частичному ответу, когда сработал предохранитель шагов графа.
_STEP_BUDGET_CAVEAT = 'Ответ неполный: сработал предохранитель шагов графа.'

#: Код причины `interrupted`, когда граф закончился без `run.terminal`: это
#: нарушение контракта исполнителя, и причина обязана попасть в `app.runs`.
GRAPH_DRAINED_CODE = 'graph_drained'

#: Безопасный для пользователя текст той же причины (без внутренних деталей).
GRAPH_DRAINED_MESSAGE = 'Запуск прерван: исполнитель завершил граф без финального статуса.'


def _mark_turn_input(graph_input: Any, *, run_id: str) -> Any:
    """Пометить стартовый `HumanMessage` хода серверным id из `run_id`.

    Id переживает resume/steer/HITL в checkpoint и позволяет отличить текущий
    ход от прошлых даже без финального AI и при повторе одинакового prompt.
    Без `run_id` (совместимые прямые вызовы) вход не меняется.
    """
    marker = turn_marker_id(run_id)
    if not marker:
        return graph_input
    if isinstance(graph_input, str):
        return {'messages': [HumanMessage(content=graph_input, id=marker)]}
    if isinstance(graph_input, Mapping):
        messages = graph_input.get('messages')
        if isinstance(messages, list) and messages:
            updated = list(messages)
            last = updated[-1]
            if isinstance(last, HumanMessage):
                updated[-1] = last.model_copy(update={'id': marker})
            else:
                updated[-1] = HumanMessage(content=str(getattr(last, 'content', last) or ''), id=marker)
            return {**graph_input, 'messages': updated}
    return graph_input


class RegistryRunExecutor:
    """Исполнить ход через `AgentHandle` из реестра и отдать нормализованные события.

    Attributes:
        registry: Реестр агентов уровня процесса (владелец привязанного checkpointer).
    """

    def __init__(  # noqa: PLR0913 - зависимости исполнителя передаются явно
        self,
        *,
        registry: AgentRegistry,
        handle_resolver: Callable[[str], Awaitable[Any]] | None = None,
        user_handle_resolver: Callable[..., Awaitable[Any]] | None = None,
        stream_modes: Sequence[StreamMode] | None = None,
        proposals: ProposalService | None = None,
        pricing: PriceResolver | None = None,
        memory_context_provider: Callable[[str], Awaitable[Any]] | None = None,
        fork_context_provider: ForkContextProvider | None = None,
        required_tools: frozenset[str] | None = None,
        side_effect_tools: frozenset[str] | None = None,
        secrets: UserSecretsService | None = None,
        citation_verifier: CitationVerifierPort | None = None,
        task_scope_resolver: SubagentTaskScopeResolverPort | None = None,
        task_workspace_dir: str = '/workspace',
        workspace_write_guard: WorkspaceWriteGuardPort | None = None,
    ) -> None:
        """Собрать исполнитель.

        Args:
            registry: Реестр агентов уровня процесса.
            handle_resolver: Подмена получения `AgentHandle` (тесты, будущий worker).
            user_handle_resolver: Резолвер графа с инструментами пользователя
                (MCP-коннекторы). Приоритетнее `handle_resolver`.
            stream_modes: Режимы стриминга; обязаны содержать `'values'`.
            proposals: Сервис durable-предложений для HITL (при `None` пауза без proposal).
            pricing: Резолвер тарифа модели; при `None` используется `LLMConfig.price_for`.
            memory_context_provider: Async-провайдер pinned-контекста памяти по `user_id`.
            fork_context_provider: Async-провайдер контекста ветки по `(conversation_id, user_id)`.
            required_tools: Инструменты, сбой которых делает результат неполным
                (`degraded(required_tool_unavailable)`).
            side_effect_tools: Инструменты с побочными эффектами; неизвестный
                исход такого вызова делает run неполным (`degraded`). Набор задаёт
                composition root, `agent_runtime` не знает продуктовых имён.
            secrets: Secret Vault service: по `request.secret_refs` привязывает
                owner-scoped разрешение секретов на egress-границе запуска и
                контекст редактирования известных значений.
            citation_verifier: Owner-scoped проверка кандидатов citations для
                `message.final.citations`; без неё citations не эмитятся.
            task_scope_resolver: Резолвер `SubagentTask` по `run_id`/скрытому
                разговору/владельцу; без него запуск `subagent` отклоняется
                fail-closed (`sandbox_unavailable`).
            task_workspace_dir: Корень workspace родительского разговора внутри
                песочницы для `TaskScope.from_task`.
            workspace_write_guard: Узкий порт координации эксклюзивного писателя;
                без него используется процесс-локальный in-memory guard.

        Raises:
            ValueError: Если `stream_modes` не содержит `'values'`.
        """
        modes = tuple(stream_modes or _STREAM_MODES)
        if 'values' not in modes:
            raise ValueError("stream_modes обязан содержать 'values': иначе нет проекции состояния")
        self._registry = registry
        self._resolve_handle = handle_resolver or registry.get_handle
        self._resolve_user_handle = user_handle_resolver
        self._stream_modes = modes
        self._proposals = proposals
        self._pricing = pricing or _default_price_resolver
        self._memory_context_provider = memory_context_provider
        self._fork_context_provider = fork_context_provider
        self._required_tools = frozenset(required_tools or ())
        self._side_effect_tools = frozenset(side_effect_tools or ())
        self._secrets = secrets
        self._citation_verifier = citation_verifier
        self._workspace = ExecutorWorkspace(
            task_scope_resolver=task_scope_resolver,
            task_workspace_dir=task_workspace_dir,
            write_guard=workspace_write_guard,
        )

    async def stream(self, request: RunRequest) -> AsyncIterator[RuntimeEvent]:
        """Запустить агента и отдавать отредактированные события рантайма.

        Args:
            request: Валидированный сервером запрос исполнения.

        Yields:
            `RuntimeEvent` (дельты, проекции, `approval.requested`, терминальный статус).
        """
        with run_secret_scope(self._secrets, user_id=request.user_id, refs=request.secret_refs):
            async with self._workspace.session(request) as outcome:
                if isinstance(outcome, RuntimeEvent):
                    yield redacted_event(outcome)
                    return
                async for event in self._stream_impl(request, workspace_binding=outcome):
                    yield redacted_event(event)

    async def _stream_impl(
        self,
        request: RunRequest,
        *,
        workspace_binding: WorkspaceBinding | None = None,
    ) -> AsyncIterator[RuntimeEvent]:
        """Исполнить ход внутри уже привязанного контекста секретов запуска."""
        binding = workspace_binding or self._workspace.default_binding(
            conversation_id=request.conversation_id,
            user_id=request.user_id,
        )
        try:
            handle = await self._handle_for(request)
        except Exception as exc:  # noqa: BLE001 - контракт порта: сбой не выходит наружу
            _log.error(
                'не удалось получить агента для исполнения',
                extra={
                    'agent': request.agent_id,
                    'run_id': request.run_id,
                    'conversation_id': request.conversation_id,
                    'user_id': request.user_id,
                    'error_type': type(exc).__name__,
                    'error_detail': masked_error_detail(exc),
                },
            )
            yield self._terminal_failed(exc)
            return

        run_prompt = ''
        turn_prompt = request.turn_prompt or request.prompt
        configurable: dict[str, Any] = dict(gearshift_configurable(request))
        if request.resume_from_checkpoint:
            # Повтор прерванного запуска: состояние уже в checkpoint, новый
            # пользовательский ход не добавляется и memory-блок не дублируется.
            graph_input: Any = None
        else:
            effective_prompt, compact_cfg = prepare_manual_compaction_turn(request.prompt, request.run_id)
            if compact_cfg:
                configurable.update(compact_cfg)
            prompt = await prompt_with_memory(self._memory_context_provider, effective_prompt, request.user_id)
            run_prompt = prompt
            turn_prompt = effective_prompt
            run_prompt = prompt
            turn_prompt = effective_prompt
            graph_input = await build_run_graph_input(
                request, handle, prompt=prompt, fork_context_provider=self._fork_context_provider
            )
            graph_input = _mark_turn_input(graph_input, run_id=request.run_id)
        durability = checkpoint_durability_of(handle)
        stream = handle.astream(
            graph_input,
            session_id=request.thread_id,
            user_id=request.user_id,
            thread_id=request.thread_id,
            run_id=request.run_id,
            goal_id=request.goal_id,
            stream_mode=list(self._stream_modes),
            reasoning=request.reasoning,
            metadata={'checkpoint_durability': durability},
            config={'configurable': configurable},
        )
        async for event in self._events_from_stream(
            stream,
            run_id=request.run_id,
            conversation_id=request.conversation_id,
            user_id=request.user_id,
            agent_id=request.agent_id,
            provider=getattr(handle, 'provider', '') or '',
            model_name=getattr(handle, 'model_name', '') or '',
            context_window=getattr(handle, 'context_window', None),
            started=perf_counter(),
            recursion_limit=getattr(handle, 'recursion_limit', 0),
            max_total_tokens=getattr(handle, 'max_total_tokens', None),
            max_wall_clock_sec=getattr(handle, 'max_wall_clock_sec', None),
            max_cost_usd=getattr(handle, 'max_cost_usd', None),
            hitl_tools=frozenset(getattr(handle, 'interrupt_on', ()) or ()),
            prime_existing=bool(request.resume_from_checkpoint),
            run_prompt=run_prompt,
            turn_prompt=turn_prompt,
            workspace_binding=binding,
        ):
            yield event

    async def inject_messages(self, request: RunRequest, *, messages: tuple[tuple[str, str], ...]) -> int:
        """Влить сообщения очереди в checkpoint перед продолжением запуска.

        Args:
            request: Параметры текущего запуска (thread/user/run).
            messages: Пары `(message_id, text)` в порядке очереди.

        Returns:
            Сколько сообщений добавлено.

        Raises:
            Exception: Сбой сборки агента или записи checkpoint — решает worker.
        """
        if not messages:
            return 0
        with run_secret_scope(self._secrets, user_id=request.user_id, refs=request.secret_refs):
            return await self._inject_messages_impl(request, messages=messages)

    async def _inject_messages_impl(
        self,
        request: RunRequest,
        *,
        messages: tuple[tuple[str, str], ...],
    ) -> int:
        """Влить сообщения очереди в checkpoint в контексте секретов запуска."""
        handle = await self._handle_for(request)
        payload = [HumanMessage(content=text, id=message_id) for message_id, text in messages]
        await handle.aupdate_state(
            {'messages': payload},
            session_id=request.thread_id,
            user_id=request.user_id,
            thread_id=request.thread_id,
            run_id=request.run_id,
            goal_id=request.goal_id,
        )
        _log.info(
            'очередь влита в checkpoint',
            extra={'run_id': request.run_id, 'count': len(payload)},
        )
        return len(payload)

    async def resume(self, request: ResumeRequest) -> AsyncIterator[RuntimeEvent]:
        """Возобновить приостановленный run через `Command(resume=...)`.

        Args:
            request: Параметры возобновления (run/agent/thread + решения человека).

        Yields:
            `RuntimeEvent` продолжения выполнения.
        """
        with run_secret_scope(self._secrets, user_id=request.user_id, refs=request.secret_refs):
            async with self._workspace.session(request) as outcome:
                if isinstance(outcome, RuntimeEvent):
                    yield redacted_event(outcome)
                    return
                async for event in self._resume_impl(request, workspace_binding=outcome):
                    yield redacted_event(event)

    async def _resume_impl(
        self,
        request: ResumeRequest,
        *,
        workspace_binding: WorkspaceBinding | None = None,
    ) -> AsyncIterator[RuntimeEvent]:
        """Возобновить граф внутри уже привязанного контекста секретов запуска."""
        binding = workspace_binding or self._workspace.default_binding(
            conversation_id=request.conversation_id,
            user_id=request.user_id,
        )
        try:
            handle = await self._handle_for(request)
        except Exception as exc:  # noqa: BLE001 - контракт порта: сбой не выходит наружу
            _log.error(
                'не удалось получить агента для resume',
                extra={
                    'agent': request.agent_id,
                    'run_id': request.run_id,
                    'conversation_id': request.conversation_id,
                    'user_id': request.user_id,
                    'error_type': type(exc).__name__,
                    'error_detail': masked_error_detail(exc),
                },
            )
            yield self._terminal_failed(exc)
            return

        durability = checkpoint_durability_of(handle)
        config: RunnableConfig = {
            'recursion_limit': getattr(handle, 'recursion_limit', 0),
            'run_name': f'agent:{handle.name}',
            'metadata': {
                **handle.base_metadata,
                'run_id': request.run_id,
                'session_id': request.thread_id,
                'thread_id': request.thread_id,
                'checkpoint_durability': durability,
            },
            'tags': list(handle.base_tags),
            'configurable': {
                'thread_id': request.thread_id,
                'user_id': request.user_id,
                'run_id': request.run_id,
                **({'goal_id': request.goal_id} if request.goal_id else {}),
                **({'reasoning': request.reasoning} if request.reasoning else {}),
                **gearshift_configurable(request),
            },
        }
        memory_message = await resume_memory_message(self._memory_context_provider, request.user_id)
        resume_command: Command[Any] = Command(
            resume={'decisions': list(request.decisions)},
            update={'messages': [memory_message]} if memory_message is not None else None,
        )
        stream = handle.graph.astream(
            resume_command,
            config=config,
            stream_mode=list(self._stream_modes),
            durability=durability,
        )
        with trace_context(
            session_id=request.thread_id,
            user_id=request.user_id,
            metadata={
                'run_id': request.run_id,
                'agent': handle.name,
                'resumed': True,
                'checkpoint_durability': durability,
            },
            tags=['resume'],
        ):
            async for event in self._events_from_stream(
                stream,
                run_id=request.run_id,
                conversation_id=request.conversation_id,
                user_id=request.user_id,
                agent_id=request.agent_id,
                provider=getattr(handle, 'provider', '') or '',
                model_name=getattr(handle, 'model_name', '') or '',
                context_window=getattr(handle, 'context_window', None),
                started=perf_counter(),
                recursion_limit=getattr(handle, 'recursion_limit', 0),
                max_total_tokens=getattr(handle, 'max_total_tokens', None),
                max_wall_clock_sec=getattr(handle, 'max_wall_clock_sec', None),
                max_cost_usd=getattr(handle, 'max_cost_usd', None),
                hitl_tools=frozenset(getattr(handle, 'interrupt_on', ()) or ()),
                prime_existing=True,
                turn_prompt=request.turn_prompt,
                prior_usage=request.prior_usage,
                elapsed_before_sec=request.elapsed_before_sec,
                workspace_binding=binding,
            ):
                yield event

    async def _handle_for(self, request: Any) -> Any:
        """Взять пользовательский граф (MCP + выбранная модель) либо общий из реестра."""
        if self._resolve_user_handle is not None:
            return await self._resolve_user_handle(
                request.agent_id,
                request.user_id,
                provider=request.provider,
                model=request.model,
            )
        return await self._resolve_handle(request.agent_id)

    async def _prompt_with_memory(self, prompt: str, user_id: str) -> str:
        """Обёртка над `prompt_with_memory` для тестов и наследников."""
        return await prompt_with_memory(self._memory_context_provider, prompt, user_id)

    async def _resume_memory_message(self, user_id: str) -> Any:
        """Обёртка над `resume_memory_message` для тестов и наследников."""
        return await resume_memory_message(self._memory_context_provider, user_id)

    async def _events_from_stream(  # noqa: C901, PLR0912, PLR0913, PLR0915 - линейный нормализатор стрима с явными ветками
        self,
        stream: Any,
        *,
        run_id: str,
        conversation_id: str,
        user_id: str,
        agent_id: str,
        provider: str,
        model_name: str,
        started: float,
        max_total_tokens: int | None,
        max_wall_clock_sec: float | None,
        context_window: int | None = None,
        max_cost_usd: float | None = None,
        hitl_tools: frozenset[str] = frozenset(),
        prime_existing: bool = False,
        run_prompt: str = '',
        turn_prompt: str = '',
        prior_usage: Mapping[str, int | float] | None = None,
        elapsed_before_sec: float = 0.0,
        recursion_limit: int = 0,
        workspace_binding: WorkspaceBinding | None = None,
    ) -> AsyncIterator[RuntimeEvent]:
        """Нормализовать поток графа в события (общий путь для старта и resume)."""
        binding = workspace_binding or self._workspace.default_binding(
            conversation_id=conversation_id,
            user_id=user_id,
        )
        usage_ledger = UsageLedger(
            max_total_tokens=max_total_tokens,
            price_hook=self._pricing,
            on_budget_exceeded=mark_degraded,
        )
        if prior_usage:
            usage_ledger.seed_root_usage(provider, model_name, prior_usage)
        accumulator = _ProjectionAccumulator(
            required_tools=self._required_tools,
            side_effect_tools=self._side_effect_tools,
            prime_existing=prime_existing,
            run_prompt=run_prompt,
            turn_prompt=turn_prompt,
            turn_marker=turn_marker_id(run_id),
            hitl_tools=hitl_tools,
            provider=provider,
            model_name=model_name,
            context_window=context_window,
            usage_ledger=usage_ledger,
        )
        started = started - max(0.0, elapsed_before_sec)
        recorder = AttemptRecorder()
        recorder_previous = bind_recorder(recorder)
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
        ledger_previous = bind_usage_ledger(usage_ledger)
        # MCP-tools читают credential текущего запуска из ContextVar.
        stack = ExitStack()
        stack.enter_context(run_credential_scope(run_id, owner_id=user_id))
        # Фоновая задача работает в workspace родителя; обычный запуск — в своём.
        self._workspace.bind_execution(stack, binding, user_id)
        stack.enter_context(summary_usage_scope(usage_ledger, provider=provider, model_name=model_name))
        reset_degraded()
        reset_compaction_result()
        reset_loop_guard()
        budget_reason: str | None = None
        pending_interrupt: tuple[Any, int, str | None, Any] | None = None
        pump = asyncio.create_task(_pump_graph_stream(stream, queue))
        try:
            try:
                while True:
                    item_kind, item = await queue.get()
                    if item_kind == 'end':
                        break
                    if item_kind == 'error':
                        raise item
                    if pending_interrupt is not None:
                        continue
                    chunk = item
                    accumulator.note_attempts(recorder.take())
                    mode, payload = _split_stream_chunk(chunk)
                    interrupts = _interrupt_count(chunk, payload)
                    if interrupts is not None:
                        # Пауза HITL подтверждается после закрытия стрима: барьер
                        # фоновых checkpoint-записей может поднять ошибку записи.
                        pending_interrupt = (chunk, interrupts, mode, payload)
                        continue
                    chunk_events = accumulator.events_for(mode, payload)
                    accumulator.note_first_token(chunk_events, started=started)
                    for event in chunk_events:
                        yield event
                    budget_reason = self._budget_reason(
                        accumulator,
                        started=started,
                        max_total_tokens=max_total_tokens,
                        max_wall_clock_sec=max_wall_clock_sec,
                        max_cost_usd=max_cost_usd,
                        provider=provider,
                        model_name=model_name,
                    )
                    if budget_reason is not None:
                        mark_degraded(budget_reason)
                        _log.warning(
                            'жёсткий бюджет исчерпан: стрим остановлен',
                            extra={'run_id': run_id, 'reason': budget_reason},
                        )
                        break
            except GraphInterrupt:
                _log.info(
                    'исполнение приостановлено (HITL)',
                    extra={
                        'run_id': run_id,
                        'conversation_id': conversation_id,
                        'user_id': user_id,
                        'agent': agent_id,
                    },
                )
                _set_span_status(RunStatus.AWAITING_DECISION.value)
                ctx = accumulator.context_snapshot_payload(compaction=consume_compaction_result())
                payload_out: dict[str, Any] = {
                    'status': RunStatus.AWAITING_DECISION.value,
                    'usage': self._usage_payload(accumulator, provider, model_name),
                    'elapsed_sec': perf_counter() - started,
                    **({'context': ctx} if ctx is not None else {}),
                }
                yield RuntimeEvent(EventKind.RUN_TERMINAL, payload_out)
                return
            except GraphDrained:
                _log.warning(
                    'поток графа исчерпан без терминального события',
                    extra={
                        'run_id': run_id,
                        'conversation_id': conversation_id,
                        'agent': agent_id,
                        'code': GRAPH_DRAINED_CODE,
                        'elapsed_sec': round(perf_counter() - started, 3),
                    },
                )
                _set_span_status(RunStatus.INTERRUPTED.value)
                yield RuntimeEvent(
                    EventKind.RUN_TERMINAL,
                    {
                        'status': RunStatus.INTERRUPTED.value,
                        'error': {'code': GRAPH_DRAINED_CODE, 'message': GRAPH_DRAINED_MESSAGE},
                    },
                )
                return
            except GraphRecursionError as exc:
                diagnostics = self._step_diagnostics(
                    accumulator,
                    recursion_limit=recursion_limit,
                    agent_id=agent_id,
                    started=started,
                )
                _log.error(
                    'предохранитель шагов графа сработал',
                    extra={'run_id': run_id, 'error_type': type(exc).__name__, **diagnostics},
                    exc_info=True,
                )
                usage = self._usage_payload(accumulator, provider, model_name)
                self._log_usage(run_id, agent_id, usage)
                if (accumulator.last_text or accumulator.streamed_text).strip():
                    # Частичный ответ сохраняем честным `degraded`, а не теряем
                    # в `failed`: история пишется только для completed/degraded.
                    mark_degraded('step_budget')
                    citations = await final_citations(accumulator, self._citation_verifier, run_id, user_id)
                    for event in terminal_sequence(
                        accumulator,
                        usage,
                        provider=provider,
                        model_name=model_name,
                        extra_caveat=_STEP_BUDGET_CAVEAT,
                        extra_payload={'diagnostics': diagnostics},
                        forced_degraded_reason='step_budget',
                        citations=citations,
                    ):
                        yield event
                else:
                    yield self._terminal_failed(exc, details=diagnostics)
                return
            except GraphBubbleUp:
                # Control-flow LangGraph не является ошибкой запуска: базовый
                # класс и его подклассы должны дойти до вызывающего кода.
                raise
            except SandboxUnavailableError as exc:
                yield sandbox_unavailable_event(
                    exc,
                    run_id=run_id,
                    conversation_id=conversation_id,
                    user_id=user_id,
                )
                return
            except Exception as exc:  # noqa: BLE001 - контракт порта: сбой не выходит наружу
                _log.error(
                    'сбой потокового исполнения агента',
                    extra={
                        'agent': agent_id,
                        'run_id': run_id,
                        'conversation_id': conversation_id,
                        'user_id': user_id,
                        'error_type': type(exc).__name__,
                        'error_detail': masked_error_detail(exc),
                    },
                    exc_info=True,
                )
                yield self._terminal_failed(exc)
                return

            # `end` кладёт `finally` pump'а: очередь не отличает конец графа от
            # остановки процесса. Фатальное исключение задачи иначе теряется в
            # `gather(return_exceptions=True)` и run фиксируется как `completed`.
            await asyncio.gather(pump, return_exceptions=True)
            fatal = fatal_pump_error(pump)
            if fatal is not None:
                raise fatal

            if pending_interrupt is not None:
                chunk, interrupts, mode, payload = pending_interrupt
                interrupt_events = accumulator.events_for(mode, payload)
                accumulator.note_first_token(interrupt_events, started=started)
                for event in interrupt_events:
                    yield event
                for event in await self._interrupt_events(
                    chunk,
                    run_id=run_id,
                    conversation_id=conversation_id,
                    user_id=user_id,
                    agent_id=agent_id,
                    interrupts=interrupts,
                    usage=self._usage_payload(accumulator, provider, model_name),
                    context=accumulator.context_snapshot_payload(compaction=consume_compaction_result()),
                    elapsed_sec=perf_counter() - started,
                    pre_action_reviews=accumulator.pre_action_reviews,
                ):
                    yield event
                return

            if budget_reason is not None:
                if not pump.done():
                    pump.cancel()
                await asyncio.gather(pump, return_exceptions=True)
                await self._close_stream(stream)
            elif max_total_tokens is not None or max_wall_clock_sec is not None or max_cost_usd is not None:
                self._apply_budgets(
                    accumulator,
                    started=started,
                    max_total_tokens=max_total_tokens,
                    max_wall_clock_sec=max_wall_clock_sec,
                    max_cost_usd=max_cost_usd,
                    provider=provider,
                    model_name=model_name,
                )
            accumulator.apply_goal_predicate()
            usage = self._usage_payload(accumulator, provider, model_name)
            self._log_usage(run_id, agent_id, usage)
            citations = (
                await final_citations(accumulator, self._citation_verifier, run_id, user_id)
                if (accumulator.last_text or accumulator.streamed_text).strip()
                else ()
            )
            for event in terminal_sequence(
                accumulator,
                usage,
                provider=provider,
                model_name=model_name,
                citations=citations,
            ):
                yield event
        finally:
            # Привязка recorder, ledger и графовый стрим не должны жить после
            # хода: следующий запуск в том же контексте увидел бы чужое.
            reset_recorder(recorder_previous)
            reset_usage_ledger(ledger_previous)
            reset_compaction_result()
            stack.close()
            if not pump.done():
                pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)
            await self._close_stream(stream)

    async def _interrupt_events(  # noqa: PLR0913 - контекст запуска и владелец прерывания передаются явно
        self,
        chunk: Any,
        *,
        run_id: str,
        conversation_id: str,
        user_id: str,
        agent_id: str,
        interrupts: int,
        usage: dict[str, float | int] | None = None,
        context: dict[str, Any] | None = None,
        elapsed_sec: float = 0.0,
        pre_action_reviews: Mapping[str, Any] | None = None,
    ) -> list[RuntimeEvent]:
        """Создать durable-предложения и события паузы HITL."""
        actions = _interrupt_actions(chunk)
        proposal_ids: list[str] = []
        if self._proposals is not None and run_id:
            # Один interrupt = один batch: решения уходят в Command(resume=...) позиционно,
            # поэтому порядок action_requests фиксируется в action_index.
            batch_id = _batch_id(run_id, actions)
            for index, action in enumerate(actions):
                review = match_review_record(
                    pre_action_reviews,
                    tool_name=str(action.get('name') or ''),
                    args=action.get('args'),
                    tool_call_id=str(action.get('id') or ''),
                )
                proposal = await self._proposals.create_from_action(
                    run_id=run_id,
                    conversation_id=conversation_id,
                    user_id=user_id,
                    action=action,
                    batch_id=batch_id,
                    action_index=index,
                    review=review,
                )
                if proposal is not None:
                    proposal_ids.append(proposal.proposal_id)

        if actions and self._proposals is not None and len(proposal_ids) != len(actions):
            # Resume передаёт решения позиционно и требует решение на каждый
            # action_request. Частичный batch сломал бы позиционный resume,
            # поэтому отказываем целиком — до показа карточек и без мутаций.
            _set_span_status(RunStatus.FAILED.value)
            return _batch_failure_events(
                actions=len(actions),
                proposals=len(proposal_ids),
                agent_id=agent_id,
                interrupts=interrupts,
                run_id=run_id,
                user_id=user_id,
            )

        _log.info(
            'исполнение приостановлено (HITL)',
            extra={
                'agent': agent_id,
                'run_id': run_id,
                'conversation_id': conversation_id,
                'user_id': user_id,
                'interrupts': interrupts,
                'proposals': len(proposal_ids),
            },
        )
        _set_span_status(RunStatus.AWAITING_DECISION.value)
        events: list[RuntimeEvent] = []
        if proposal_ids:
            approval: ApprovalRequestedPayload = {'proposal_ids': proposal_ids}
            events.append(RuntimeEvent(EventKind.APPROVAL_REQUESTED, dict(approval)))
        terminal: dict[str, Any] = {
            'status': RunStatus.AWAITING_DECISION.value,
            'interrupt_count': interrupts,
            'usage': usage,
            'elapsed_sec': elapsed_sec,
            **({'context': context} if context is not None else {}),
        }
        if proposal_ids:
            terminal['proposal_ids'] = proposal_ids
        events.append(RuntimeEvent(EventKind.RUN_TERMINAL, terminal))
        return events

    def _budget_reason(
        self,
        accumulator: _ProjectionAccumulator,
        *,
        started: float,
        max_total_tokens: int | None,
        max_wall_clock_sec: float | None,
        max_cost_usd: float | None = None,
        provider: str = '',
        model_name: str = '',
    ) -> str | None:
        """Вернуть причину исчерпания жёсткого бюджета (или `None`)."""
        accumulator.sync_usage()
        if max_wall_clock_sec is not None and perf_counter() - started > max_wall_clock_sec:
            return 'time_budget'
        if max_total_tokens is not None and accumulator.total_tokens > max_total_tokens:
            return 'token_budget'
        if max_cost_usd is not None and self._cost_so_far(accumulator, provider, model_name) > max_cost_usd:
            return 'cost_budget'
        return None

    def _cost_so_far(self, accumulator: _ProjectionAccumulator, provider: str, model_name: str) -> float:
        """Стоимость уже потраченных токенов родителя по тарифу (0.0 без тарифа)."""
        price = self._pricing(provider, model_name)
        if price is None:
            return 0.0
        input_tokens, output_tokens = accumulator.cost_tokens()
        return input_tokens / 1_000_000 * price.input_per_1m + output_tokens / 1_000_000 * price.output_per_1m

    def _apply_budgets(
        self,
        accumulator: _ProjectionAccumulator,
        *,
        started: float,
        max_total_tokens: int | None,
        max_wall_clock_sec: float | None,
        max_cost_usd: float | None = None,
        provider: str = '',
        model_name: str = '',
    ) -> None:
        """Пометить run как `degraded`, если бюджет превышен (страховка после стрима)."""
        reason = self._budget_reason(
            accumulator,
            started=started,
            max_total_tokens=max_total_tokens,
            max_wall_clock_sec=max_wall_clock_sec,
            max_cost_usd=max_cost_usd,
            provider=provider,
            model_name=model_name,
        )
        if reason is not None:
            mark_degraded(reason)

    @staticmethod
    async def _close_stream(stream: Any) -> None:
        """Закрыть поток графа после жёсткой остановки по бюджету."""
        aclose = getattr(stream, 'aclose', None)
        if aclose is None:
            return
        try:
            await aclose()
        except Exception as exc:  # noqa: BLE001 - закрытие не должно менять терминальный статус
            _log.debug('ошибка закрытия стрима после бюджета', extra={'error_type': type(exc).__name__})

    def _usage_payload(
        self,
        accumulator: _ProjectionAccumulator,
        provider: str,
        model_name: str,
    ) -> dict[str, float | int] | None:
        """Собрать usage и, если настроен тариф, стоимость root-токенов запуска."""
        usage = accumulator.usage_payload()
        if usage is None:
            return None
        price = self._pricing(provider, model_name)
        if price is None:
            return dict(usage)
        input_tokens, output_tokens = accumulator.cost_tokens()
        cost = input_tokens / 1_000_000 * price.input_per_1m + output_tokens / 1_000_000 * price.output_per_1m
        return {**usage, 'cost_usd': round(cost, 6)}

    @staticmethod
    def _log_usage(run_id: str, agent_id: str, usage: dict[str, float | int] | None) -> None:
        """Залогировать суммарный usage запуска (если провайдер его вернул).

        DEBUG, а не INFO: usage уже лежит в `run.terminal` и `app.run_metrics`.
        Ключевое бизнес-событие запуска — финал, а не метрика токенов.
        """
        if usage is None:
            return
        _log.debug(
            'использование токенов запуска',
            extra={'run_id': run_id, 'agent': agent_id, **usage},
        )

    @staticmethod
    def _step_diagnostics(
        accumulator: _ProjectionAccumulator,
        *,
        recursion_limit: int,
        agent_id: str,
        started: float,
    ) -> dict[str, Any]:
        """Собрать машинную диагностику срабатывания предохранителя шагов.

        Аргументы инструмента не попадают в событие и лог: только digest первых
        16 hex, по которому видно повтор, но не payload.
        """
        diagnostics: dict[str, Any] = {
            'recursion_limit': recursion_limit,
            'model_call_count': accumulator.model_call_count,
            'tool_call_count': accumulator.tool_call_count,
            'last_tool': accumulator.last_tool_name(),
            'agent_id': agent_id,
            'subagent': accumulator.last_subagent(),
            'duration_ms': round((perf_counter() - started) * 1000, 2),
        }
        digest = accumulator.last_tool_args_digest()
        if digest:
            diagnostics['last_tool_args_digest'] = digest
        return diagnostics

    @staticmethod
    def _terminal_failed(exc: BaseException, *, details: dict[str, Any] | None = None) -> RuntimeEvent:
        """Собрать терминальное событие со статусом `failed` и типизированной ошибкой."""
        return _terminal_failed_event(exc, details=details)


__all__ = ['RegistryRunExecutor', '_set_span_error']
