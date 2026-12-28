"""Сборка durable run-стека.

Одна фабрика собирает run-стек на готовом `StorageBundle`. Набор use cases и их
взаимные зависимости одинаковы; меняются только адаптеры хранилищ.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from src.agent_core.agent_tracing import (
    current_trace_id,
    current_traceparent,
    flush_tracing,
    run_span_context,
)
from src.agent_core.registry import SPECULATIVE_FORK_ASSISTANT_ID
from src.application.approvals.resolve_approval import ResolveApprovalUseCase
from src.application.approvals.resume_run import ResumeRunUseCase
from src.application.autonomy.hitl import AutonomyHitlService
from src.application.conversations.fork_queries import GetForkContextQuery
from src.application.runs.coordinator import RunCoordinator
from src.application.runs.credentials import RequiredCredentialsResolver
from src.application.runs.fork_turn import StartForkedTurnUseCase
from src.application.runs.lifecycle import (
    CancelRunUseCase,
    ExpireStaleProposalsUseCase,
)
from src.application.runs.queries import (
    GetActiveRunQuery,
    GetConversationRunQuery,
    GetRunSnapshotQuery,
)
from src.application.runs.queue import (
    EnqueueRunMessageUseCase,
    ListRunQueueQuery,
    RequestSteerUseCase,
)
from src.application.runs.steer_triage import (
    ListSteerProposalsQuery,
    ResolveSteerProposalUseCase,
    TriageActiveRunMessageUseCase,
)
from src.application.runs.turn import AcceptTurnUseCase
from src.application.runs.worker import RunWorker
from src.application.speculative_fork.actions import (
    AdoptSpeculativeBranchUseCase,
    ResolveForkProposalUseCase,
)
from src.application.speculative_fork.adjudicator_service import ForkAdjudicatorService
from src.application.speculative_fork.advisor import ForkAdvisorService
from src.application.speculative_fork.queries import GetForkGroupQuery, ListForkGroupsQuery
from src.application.speculative_fork.start import StartSpeculativeForkUseCase
from src.bootstrap.tools.tool_catalog import TOOL_CRITICALITY, side_effect_tool_names
from src.infrastructure.agent_runtime import RegistryRunExecutor
from src.infrastructure.agent_runtime.file_memory_context import build_file_memory_context_provider

if TYPE_CHECKING:
    from src.agent_core.registry import AgentRegistry
    from src.application.approvals.ports import ProposalDecisionUnitOfWorkPort, ProposalRepositoryPort
    from src.application.approvals.proposal_service import ProposalService
    from src.application.autonomy.ports import AutonomyGatePort, UserAutonomySettingsRepositoryPort
    from src.application.citations import CitationVerifierPort
    from src.application.conversations.history import ConversationHistoryService
    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.identity.ports import AccountDataPort
    from src.application.identity.selection import ResolveAgentSelectionUseCase
    from src.application.llm.service import UserLLMProviderService
    from src.application.mcp.service import UserMCPService
    from src.application.memory_workspace.service import MemoryWorkspaceService
    from src.application.runs.ports import (
        GearshiftResolverPort,
        RunEventStorePort,
        RunFinalizerPort,
        RunMessageQueuePort,
        RunRepositoryPort,
        TurnAcceptUnitOfWorkPort,
    )
    from src.application.runs.steer_triage import (
        SteerProposalRepositoryPort,
        SteerTriageClassifierPort,
    )
    from src.application.runs.terminal_hooks import RunTerminalHookPort
    from src.application.speculative_fork.ports import (
        BranchAdjudicatorPort,
        ForkAdvisorPort,
        ForkGroupRepositoryPort,
    )
    from src.infrastructure.config import RunExecutionConfig


@dataclass(frozen=True, slots=True)
class RunStackDeps:
    """Зависимости, из которых собирается run-стек (PostgreSQL или тестовый bundle)."""

    registry: AgentRegistry
    selection: ResolveAgentSelectionUseCase
    history: ConversationHistoryService
    conversations: ConversationRepositoryPort
    proposals: ProposalRepositoryPort
    decision_uow: ProposalDecisionUnitOfWorkPort
    proposal_service: ProposalService
    run_config: RunExecutionConfig
    run_repository: RunRepositoryPort
    run_events: RunEventStorePort
    run_messages: RunMessageQueuePort
    steer_proposals: SteerProposalRepositoryPort
    fork_groups: ForkGroupRepositoryPort
    finalizer: RunFinalizerPort
    turn_accept_uow: TurnAcceptUnitOfWorkPort
    worker_mode: bool
    llm_providers: UserLLMProviderService | None = None
    mcp_servers: UserMCPService | None = None
    secrets: Any | None = None
    memory_context_provider: Any | None = None
    user_handle_resolver: Any | None = None
    tombstones: AccountDataPort | None = None
    sweep_deleted: Any | None = None
    terminal_hooks: tuple[RunTerminalHookPort, ...] = ()
    reconcile_goals: Any | None = None
    steer_classifier: SteerTriageClassifierPort | None = None
    max_side_branch_per_run: int = 3
    gearshift_resolver: GearshiftResolverPort | None = None
    autonomy_gate: AutonomyGatePort | None = None
    autonomy_settings: UserAutonomySettingsRepositoryPort | None = None
    fork_advisor: ForkAdvisorPort | None = None
    fork_adjudicator: BranchAdjudicatorPort | None = None
    speculative_fork_enabled: bool = False
    citation_verifier: CitationVerifierPort | None = None


@dataclass(frozen=True, slots=True)
class RunStack:
    """Собранный run-стек: одна фабрика для обоих этапов связывания."""

    run_repository: RunRepositoryPort
    run_events: RunEventStorePort
    coordinator: RunCoordinator
    executor: RegistryRunExecutor
    accept_turn_use_case: AcceptTurnUseCase
    start_forked_turn_use_case: StartForkedTurnUseCase
    resolve_approval_use_case: ResolveApprovalUseCase
    resume_run_use_case: ResumeRunUseCase
    cancel_run_use_case: CancelRunUseCase
    enqueue_run_message_use_case: EnqueueRunMessageUseCase
    triage_run_message_use_case: TriageActiveRunMessageUseCase
    list_steer_proposals_query: ListSteerProposalsQuery
    resolve_steer_proposal_use_case: ResolveSteerProposalUseCase
    request_steer_use_case: RequestSteerUseCase
    list_run_queue_query: ListRunQueueQuery
    expire_stale_proposals_use_case: ExpireStaleProposalsUseCase
    get_run_snapshot_query: GetRunSnapshotQuery
    get_active_run_query: GetActiveRunQuery
    get_conversation_run_query: GetConversationRunQuery
    run_worker: RunWorker | None
    start_speculative_fork_use_case: StartSpeculativeForkUseCase
    list_fork_groups_query: ListForkGroupsQuery
    get_fork_group_query: GetForkGroupQuery
    resolve_fork_proposal_use_case: ResolveForkProposalUseCase
    adopt_speculative_branch_use_case: AdoptSpeculativeBranchUseCase
    fork_advisor_service: ForkAdvisorService | None = None
    fork_adjudicator_service: ForkAdjudicatorService | None = None
    gearshift_resolver: GearshiftResolverPort | None = None
    autonomy_hitl_service: AutonomyHitlService | None = None


def build_run_stack(deps: RunStackDeps) -> RunStack:
    """Собрать run-стек один раз на выбранных адаптерах."""
    coordinator = RunCoordinator(
        runs=deps.run_repository,
        events=deps.run_events,
        lease_seconds=deps.run_config.worker_lease_seconds,
        persist_deltas=deps.worker_mode,
        finalizer=deps.finalizer,
    )
    executor = RegistryRunExecutor(
        registry=deps.registry,
        proposals=deps.proposal_service,
        memory_context_provider=deps.memory_context_provider,
        fork_context_provider=GetForkContextQuery(conversations=deps.conversations).execute,
        user_handle_resolver=deps.user_handle_resolver,
        required_tools=frozenset(name for name, kind in TOOL_CRITICALITY.items() if kind == 'required'),
        side_effect_tools=side_effect_tool_names(),
        secrets=deps.secrets,
        citation_verifier=deps.citation_verifier,
    )
    accept = AcceptTurnUseCase(
        selection=deps.selection,
        runs=coordinator,
        execution_mode='worker' if deps.worker_mode else 'inprocess',
        unit_of_work=deps.turn_accept_uow,
        history=deps.history,
        conversations=deps.conversations,
        # Без резолвера `required_credentials` остаётся пустым (fail-open приёма):
        # имена ключей — подсказка клиенту, а не условие запуска.
        credentials=RequiredCredentialsResolver(llm=deps.llm_providers, mcp=deps.mcp_servers),
        model_capabilities=deps.llm_providers,
        secrets=deps.secrets,
        trace_context=run_span_context,
        trace_parent_provider=current_traceparent,
        trace_id_provider=current_trace_id,
        gearshift=deps.gearshift_resolver,
    )
    fork_turn = StartForkedTurnUseCase(
        selection=deps.selection,
        runs=coordinator,
        execution_mode='worker' if deps.worker_mode else 'inprocess',
        unit_of_work=deps.turn_accept_uow,
        history=deps.history,
        conversations=deps.conversations,
        credentials=RequiredCredentialsResolver(llm=deps.llm_providers, mcp=deps.mcp_servers),
        model_capabilities=deps.llm_providers,
        secrets=deps.secrets,
        trace_context=run_span_context,
        trace_parent_provider=current_traceparent,
        trace_id_provider=current_trace_id,
        gearshift=deps.gearshift_resolver,
    )
    resolve = ResolveApprovalUseCase(
        uow=deps.decision_uow,
        approval_ttl=timedelta(hours=deps.run_config.approval_ttl_hours),
    )
    resume = ResumeRunUseCase(
        runs=coordinator,
    )
    cancel = CancelRunUseCase(runs=coordinator, proposals=deps.proposals)
    enqueue_message = EnqueueRunMessageUseCase(
        runs=coordinator,
        queue=deps.run_messages,
        history=deps.history,
    )
    triage_message = TriageActiveRunMessageUseCase(
        runs=deps.run_repository,
        queue=deps.run_messages,
        enqueue=enqueue_message,
        proposals=deps.steer_proposals,
        classifier=deps.steer_classifier,
        max_side_branch_per_run=deps.max_side_branch_per_run,
    )
    list_steer_proposals = ListSteerProposalsQuery(runs=deps.run_repository, proposals=deps.steer_proposals)
    resolve_steer_proposal = ResolveSteerProposalUseCase(
        proposals=deps.steer_proposals,
        runs=deps.run_repository,
        enqueue=enqueue_message,
        accept_turn=accept,
    )
    request_steer = RequestSteerUseCase(runs=coordinator, queue=deps.run_messages)
    list_queue = ListRunQueueQuery(runs=coordinator, queue=deps.run_messages)
    expire = ExpireStaleProposalsUseCase(
        runs=coordinator,
        proposals=deps.proposals,
        ttl=timedelta(hours=deps.run_config.approval_ttl_hours),
    )
    autonomy_hitl: AutonomyHitlService | None = None
    if deps.autonomy_settings is not None:
        autonomy_hitl = AutonomyHitlService(
            settings=deps.autonomy_settings,
            proposals=deps.proposals,
            resolve=resolve,
            runs=coordinator,
            gate=deps.autonomy_gate,
        )
    credentials = RequiredCredentialsResolver(llm=deps.llm_providers, mcp=deps.mcp_servers)
    start_speculative = StartSpeculativeForkUseCase(
        runs=coordinator,
        unit_of_work=deps.turn_accept_uow,
        history=deps.history,
        conversations=deps.conversations,
        groups=deps.fork_groups,
        credentials=credentials,
        secrets=deps.secrets,
        agent_id=SPECULATIVE_FORK_ASSISTANT_ID,
    )
    fork_advisor_service = (
        ForkAdvisorService(
            advisor=deps.fork_advisor,
            groups=deps.fork_groups,
            runs=deps.run_repository,
            history=deps.history,
            conversations=deps.conversations,
            start_speculative=start_speculative,
            speculative_fork_enabled=deps.speculative_fork_enabled,
        )
        if deps.fork_advisor is not None
        else None
    )
    fork_adjudicator_service = (
        ForkAdjudicatorService(
            groups=deps.fork_groups,
            runs=deps.run_repository,
            adjudicator=deps.fork_adjudicator,
            conversations=deps.conversations,
            history=deps.history,
        )
        if deps.fork_adjudicator is not None
        else None
    )
    list_fork_groups = ListForkGroupsQuery(
        groups=deps.fork_groups,
        runs=deps.run_repository,
        conversations=deps.conversations,
        enabled=deps.fork_advisor is not None,
    )
    get_fork_group = GetForkGroupQuery(
        groups=deps.fork_groups,
        runs=deps.run_repository,
        conversations=deps.conversations,
    )
    resolve_fork_proposal = ResolveForkProposalUseCase(
        groups=deps.fork_groups,
        runs=deps.run_repository,
        conversations=deps.conversations,
    )
    adopt_speculative_branch = AdoptSpeculativeBranchUseCase(
        groups=deps.fork_groups,
        runs=deps.run_repository,
        conversations=deps.conversations,
    )
    worker = (
        RunWorker(
            runs=coordinator,
            executor=executor,
            resumer=executor,
            worker_id=deps.run_config.worker_id,
            poll_interval=deps.run_config.worker_poll_seconds,
            claim_batch=deps.run_config.worker_claim_batch,
            max_concurrent_runs=deps.run_config.worker_max_concurrent_runs,
            max_active_runs_per_user=deps.run_config.worker_max_active_runs_per_user,
            drain_timeout=deps.run_config.worker_drain_seconds,
            delta_flush_interval=deps.run_config.worker_delta_flush_ms / 1000.0,
            proposals=deps.proposals,
            history=deps.history,
            expire_stale=expire.execute,
            sweep_deleted=deps.sweep_deleted,
            tombstones=deps.tombstones,
            terminal_hooks=deps.terminal_hooks,
            reconcile_goals=deps.reconcile_goals,
            flush_tracing=flush_tracing,
            run_messages=deps.run_messages,
            trace_context=run_span_context,
            trace_id_provider=current_trace_id,
            autonomy=autonomy_hitl,
            fork_advisor=fork_advisor_service,
            fork_adjudicator=fork_adjudicator_service,
        )
        if deps.worker_mode
        else None
    )
    return RunStack(
        run_repository=deps.run_repository,
        run_events=deps.run_events,
        coordinator=coordinator,
        executor=executor,
        accept_turn_use_case=accept,
        start_forked_turn_use_case=fork_turn,
        resolve_approval_use_case=resolve,
        resume_run_use_case=resume,
        cancel_run_use_case=cancel,
        enqueue_run_message_use_case=enqueue_message,
        triage_run_message_use_case=triage_message,
        list_steer_proposals_query=list_steer_proposals,
        resolve_steer_proposal_use_case=resolve_steer_proposal,
        request_steer_use_case=request_steer,
        list_run_queue_query=list_queue,
        expire_stale_proposals_use_case=expire,
        get_run_snapshot_query=GetRunSnapshotQuery(runs=deps.run_repository),
        get_active_run_query=GetActiveRunQuery(runs=deps.run_repository, events=deps.run_events),
        get_conversation_run_query=GetConversationRunQuery(runs=deps.run_repository, events=deps.run_events),
        run_worker=worker,
        fork_advisor_service=fork_advisor_service,
        fork_adjudicator_service=fork_adjudicator_service,
        start_speculative_fork_use_case=start_speculative,
        list_fork_groups_query=list_fork_groups,
        get_fork_group_query=get_fork_group,
        resolve_fork_proposal_use_case=resolve_fork_proposal,
        adopt_speculative_branch_use_case=adopt_speculative_branch,
        gearshift_resolver=deps.gearshift_resolver,
        autonomy_hitl_service=autonomy_hitl,
    )


def memory_context_provider(
    *,
    file_memory: MemoryWorkspaceService | None = None,
) -> Any | None:
    """Вернуть async-провайдер pinned-контекста `MEMORY.md` или `None`.

    Файловая память — единственный контур: при `file_memory=None` (disabled)
    провайдер отсутствует, и executor не вставляет блок памяти.
    """
    if file_memory is None:
        return None
    return build_file_memory_context_provider(file_memory)


__all__ = [
    'RunStack',
    'RunStackDeps',
    'build_run_stack',
    'memory_context_provider',
]
