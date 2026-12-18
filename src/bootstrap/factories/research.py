"""Сборка слоя фоновых исследовательских задач."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.application.research_tasks.cancel import CancelResearchTaskUseCase
from src.application.research_tasks.progress import ResearchProgressService
from src.application.research_tasks.queries import (
    GetResearchTaskQuery,
    GetResearchTaskResultQuery,
    ListResearchTasksQuery,
)
from src.application.research_tasks.reconcile import ReconcileUserResearchTasksUseCase
from src.application.research_tasks.start import StartResearchTaskUseCase

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from src.application.conversations.ports import ConversationRepositoryPort
    from src.application.research_tasks.ports import ResearchTaskRepositoryPort
    from src.application.runs.lifecycle import CancelRunUseCase
    from src.application.runs.ports import RunRepositoryPort
    from src.application.runs.turn import AcceptTurnUseCase

__all__ = ['ResearchServices', 'build_research_progress', 'build_research_services']


@dataclass(frozen=True, slots=True)
class ResearchServices:
    """Собранные сценарии и хуки исследовательских задач."""

    progress: ResearchProgressService
    start: StartResearchTaskUseCase
    cancel: CancelResearchTaskUseCase
    list: ListResearchTasksQuery
    get: GetResearchTaskQuery
    result: GetResearchTaskResultQuery
    reconcile: ReconcileUserResearchTasksUseCase


def build_research_progress(*, tasks: ResearchTaskRepositoryPort) -> ResearchProgressService:
    """Собрать терминальный хук прогресса исследовательских задач."""
    return ResearchProgressService(tasks=tasks)


def build_research_services(
    *,
    tasks: ResearchTaskRepositoryPort,
    runs: RunRepositoryPort,
    conversations: ConversationRepositoryPort,
    accept_turn: AcceptTurnUseCase,
    cancel_run: CancelRunUseCase,
    progress: ResearchProgressService | None = None,
    clock: Callable[[], datetime] | None = None,
) -> ResearchServices:
    """Собрать use cases и запросы исследовательских задач."""
    hooks = progress or ResearchProgressService(tasks=tasks, clock=clock)
    return ResearchServices(
        progress=hooks,
        start=StartResearchTaskUseCase(tasks=tasks, accept_turn=accept_turn, clock=clock),
        cancel=CancelResearchTaskUseCase(tasks=tasks, cancel_run=cancel_run, clock=clock),
        list=ListResearchTasksQuery(tasks=tasks),
        get=GetResearchTaskQuery(tasks=tasks),
        result=GetResearchTaskResultQuery(tasks=tasks, conversations=conversations),
        reconcile=ReconcileUserResearchTasksUseCase(tasks=tasks, runs=runs, clock=clock),
    )
