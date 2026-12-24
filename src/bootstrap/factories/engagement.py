"""Сборка engagement-слоя: уведомления, цели и read-only агент поддержки."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.agent_core.registry import SUPPORT_ASSISTANT_SPEC
from src.application.approvals.proposal_service import PROPOSE_SUPPORT_ISSUE_TOOL
from src.application.goals.notifier import NotificationGoalNotifier
from src.application.goals.progress import GoalProgressService
from src.application.goals.queries import GetGoalQuery, ListGoalsQuery
from src.application.goals.reconcile import ReconcileStuckGoalsUseCase, ReconcileUserGoalsUseCase
from src.application.goals.service import GoalService
from src.application.notifications.queries import CountUnreadNotificationsQuery, ListNotificationsQuery
from src.application.notifications.service import NotificationPolicy, NotificationService
from src.application.support.diagnostics import SupportDiagnosticsService
from src.bootstrap.factories.internal_mcp import register_support_tools
from src.bootstrap.factories.mcp import with_required_tools
from src.bootstrap.support.proposals import SupportProposalGateway
from src.bootstrap.tools.support_tools import build_support_tools
from src.infrastructure.config import NotificationsConfig
from src.infrastructure.config.features import FeatureConfig, FeatureState
from src.infrastructure.config.support import SupportConfig
from src.infrastructure.github import GitHubIssuesClient
from src.infrastructure.logging import get_logger
from src.infrastructure.persistence import FailClosedGoalArtifactAdapter

if TYPE_CHECKING:
    from src.agent_core.mcp.internal import InternalMCPGateway
    from src.agent_core.registry import AgentRegistry
    from src.application.approvals.ports import ProposalRepositoryPort, WriteOperationJournalPort
    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.goals.ports import GoalRepositoryPort
    from src.application.goals.start import StartGoalUseCase
    from src.application.notifications.ports import NotificationStorePort
    from src.application.runs.ports import RunEventStorePort, RunRepositoryPort

_log = get_logger(__name__)

__all__ = ['Engagement', 'SupportRuntime', 'build_engagement', 'build_support']


class _LateGoalStarter:
    """Отложенная ссылка на `StartGoalUseCase` для прогресса цели.

    Прогресс собирается до run-стека, а старт следующего шага требует приём
    хода из этого стека: ссылка связывается после сборки.
    """

    def __init__(self) -> None:
        self._start: StartGoalUseCase | None = None

    def bind(self, start: StartGoalUseCase) -> None:
        """Запомнить сценарий старта."""
        self._start = start

    async def start_next(self, *, user_id: str, goal_id: str, prompt: str) -> None:
        """Выпустить следующий запуск цели, если сценарий уже собран."""
        if self._start is None:
            return
        await self._start.execute(user_id=user_id, user_role='user', goal_id=goal_id, prompt=prompt)


@dataclass(frozen=True, slots=True)
class Engagement:
    """Собранные уведомления и цели."""

    notification_service: NotificationService
    list_notifications_query: ListNotificationsQuery
    count_unread_notifications_query: CountUnreadNotificationsQuery
    goal_service: GoalService
    goal_starter: _LateGoalStarter
    goal_progress: GoalProgressService
    reconcile_goals: ReconcileStuckGoalsUseCase
    reconcile_user_goals: ReconcileUserGoalsUseCase
    get_goal_query: GetGoalQuery
    list_goals_query: ListGoalsQuery


def build_engagement(
    *,
    notifications: NotificationStorePort,
    goals: GoalRepositoryPort,
    conversations: ConversationRepositoryPort,
    runs: RunRepositoryPort,
) -> Engagement:
    """Собрать уведомления и цели в порядке зависимостей."""
    notifications_config = NotificationsConfig.load()
    notification_policy = NotificationPolicy(enabled=notifications_config.enabled)
    notification_service = NotificationService(
        store=notifications,
        policy=notification_policy,
    )
    list_notifications_query = ListNotificationsQuery(store=notifications, policy=notification_policy)
    count_unread_notifications_query = CountUnreadNotificationsQuery(
        store=notifications,
        policy=notification_policy,
    )
    goal_service = GoalService(
        repository=goals,
        artifacts=FailClosedGoalArtifactAdapter(),
        conversations=conversations,
        notifier=NotificationGoalNotifier(notifications=notification_service),
    )
    goal_starter = _LateGoalStarter()
    goal_progress = GoalProgressService(goals=goals, service=goal_service, starter=goal_starter)
    reconcile_goals = ReconcileStuckGoalsUseCase(
        goals=goals,
        runs=runs,
        service=goal_service,
    )
    reconcile_user_goals = ReconcileUserGoalsUseCase(
        goals=goals,
        runs=runs,
        service=goal_service,
        progress=goal_progress,
    )
    get_goal_query = GetGoalQuery(goals=goals)
    list_goals_query = ListGoalsQuery(goals=goals)
    return Engagement(
        notification_service=notification_service,
        list_notifications_query=list_notifications_query,
        count_unread_notifications_query=count_unread_notifications_query,
        goal_service=goal_service,
        goal_starter=goal_starter,
        goal_progress=goal_progress,
        reconcile_goals=reconcile_goals,
        reconcile_user_goals=reconcile_user_goals,
        get_goal_query=get_goal_query,
        list_goals_query=list_goals_query,
    )


@dataclass(frozen=True, slots=True)
class SupportRuntime:
    """Собранный контур поддержки: gateway для proposal_service и publisher.

    Publisher хранится отдельно, чтобы `AppContainer.aclose()` закрыл его
    общий `httpx.AsyncClient`; при выключенной фиче оба поля `None`.
    """

    gateway: SupportProposalGateway | None = None
    publisher: GitHubIssuesClient | None = None


def build_support(
    *,
    registry: AgentRegistry,
    proposals: ProposalRepositoryPort,
    journal: WriteOperationJournalPort,
    runs: RunRepositoryPort,
    events: RunEventStorePort,
    internal_mcp: InternalMCPGateway,
) -> SupportRuntime:
    """Зарегистрировать read-only агента поддержки при включённом флаге.

    Возвращает gateway и закрываемый publisher; при выключенной фиче — пустой
    `SupportRuntime`.
    """
    support_config = SupportConfig.load()
    if FeatureConfig.load().support_assistant is not FeatureState.ON:
        return SupportRuntime()
    support_diagnostics = SupportDiagnosticsService(runs=runs, events=events)
    support_gateway = SupportProposalGateway(diagnostics=support_diagnostics, config=support_config)
    publisher = None
    if support_config.github.enabled:
        token = support_config.github.token.get_secret_value().strip()
        if token and support_config.github.repo:
            publisher = GitHubIssuesClient(
                token=token,
                repo=support_config.github.repo,
                api_url=support_config.github.api_url,
                timeout_sec=support_config.github.timeout_sec,
            )
        else:
            _log.warning('поддержка: GitHub-обращения выключены, нет токена или репозитория')
    support_tools = build_support_tools(
        diagnostics=support_diagnostics,
        proposals=proposals,
        journal=journal,
        publisher=publisher,
        labels=support_config.github.labels,
    )
    # Поздняя регистрация: набор поддержки добавляется в общий шлюз отдельным
    # scope строго из справки/диагностики (+ обращения при публикаторе).
    scoped_tools = register_support_tools(internal_mcp, support_tools)
    capabilities = SUPPORT_ASSISTANT_SPEC.capabilities
    if publisher is not None:
        capabilities = capabilities.model_copy(
            update={
                'interrupt_on': {PROPOSE_SUPPORT_ISSUE_TOOL: True},
                'side_effect_tools': (*capabilities.side_effect_tools, PROPOSE_SUPPORT_ISSUE_TOOL),
            }
        )
    registry.register(
        with_required_tools(
            SUPPORT_ASSISTANT_SPEC.model_copy(update={'tools': scoped_tools, 'capabilities': capabilities})
        )
    )
    _log.info('агент поддержки зарегистрирован', extra={'tools': [tool.name for tool in scoped_tools]})
    return SupportRuntime(gateway=support_gateway, publisher=publisher)
