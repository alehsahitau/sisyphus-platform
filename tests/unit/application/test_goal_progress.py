"""Прогресс цели по финалу запуска и старт цели."""

from __future__ import annotations

import contextlib
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from tests.support.storage import InMemoryConversationRepository
from tests.support.storage.goals_store import InMemoryGoalRepository

from src.application.errors import InvalidCommandError
from src.application.events import RunStatus
from src.application.goals.dto import CreateGoalCommand
from src.application.goals.progress import GoalProgressService
from src.application.goals.reconcile import ReconcileStuckGoalsUseCase, ReconcileUserGoalsUseCase
from src.application.goals.service import GoalService
from src.application.goals.start import StartGoalUseCase
from src.application.runs.dto import RunRecord
from src.domain.goal import GoalArtifactType, GoalBudget, GoalStatus

_NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


class _Artifacts:
    """Артефакт существует для заранее заданных ссылок."""

    def __init__(self, known: set[tuple[str, str, int]] | None = None) -> None:
        self.known = known or set()

    async def exists(self, *, user_id: str, artifact_type: Any, artifact_ref: str, version: int) -> bool:
        return (artifact_ref, user_id, version) in self.known


class _Notifier:
    """Фиксация уведомлений о готовности цели."""

    def __init__(self) -> None:
        self.ready: list[str] = []

    async def goal_ready(self, *, user_id: str, goal_id: str) -> None:
        self.ready.append(goal_id)


class _Starter:
    """Фиксация запуска следующего шага."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def start_next(self, *, user_id: str, goal_id: str, prompt: str) -> None:
        self.prompts.append(prompt)


class _Runs:
    """Активный и последний запуск разговора задаются тестом."""

    def __init__(self, active: Any | None = None, latest: Any | None = None) -> None:
        self.active = active
        self.latest = latest

    async def find_active_by_conversation(self, conversation_id: str) -> Any | None:
        return self.active

    async def find_latest_by_conversation(self, conversation_id: str) -> Any | None:
        return self.latest


class _AcceptTurn:
    """Приём хода без durable-запуска: запоминает команду."""

    def __init__(self) -> None:
        self.commands: list[Any] = []

    async def execute(self, command: Any) -> RunRecord:
        self.commands.append(command)
        return _record(goal_id=command.goal_id, status=RunStatus.ACCEPTED)


def _record(*, goal_id: str, status: RunStatus) -> RunRecord:
    """Минимальная запись запуска с целью."""
    return RunRecord(
        run_id='run-1',
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='user-a',
        agent_id='assistant',
        status=status,
        goal_id=goal_id,
        execution_class='goal',
        created_at=_NOW,
        updated_at=_NOW,
    )


def _service(repository: InMemoryGoalRepository, artifacts: _Artifacts | None = None) -> GoalService:
    """Сервис цели с детерминированными временем и id."""
    counter = iter(range(1, 100))
    return GoalService(
        repository=repository,
        artifacts=artifacts or _Artifacts(),
        conversations=InMemoryConversationRepository(),
        notifier=_Notifier(),
        clock=lambda: _NOW,
        id_factory=lambda: f'goal_{next(counter)}',
    )


async def _draft(repository: InMemoryGoalRepository, service: GoalService) -> Any:
    """Создать и запустить цель без артефакта."""
    goal = await service.create(
        CreateGoalCommand(
            user_id='user-a',
            conversation_id='conv-1',
            agent_id='assistant',
            title='Вариант плана',
            result_contract='Подготовить вариант на подтверждённых фактах',
        )
    )
    return await service.start(user_id='user-a', goal_id=goal.goal_id)


async def test_completed_run_with_artifact_goes_to_review() -> None:
    """Успешный запуск с проверенным артефактом отправляет цель на ревью."""
    # Arrange
    repository = InMemoryGoalRepository()
    notifier = _Notifier()
    service = GoalService(
        repository=repository,
        artifacts=_Artifacts({('variant-1', 'user-a', 2)}),
        conversations=InMemoryConversationRepository(),
        notifier=notifier,
        clock=lambda: _NOW,
        id_factory=lambda: 'goal_1',
    )
    goal = await _draft(repository, service)
    await service.attach_artifact(
        user_id='user-a',
        goal_id=goal.goal_id,
        artifact_type=GoalArtifactType.DOCUMENT,
        artifact_ref='variant-1',
        artifact_version=2,
    )
    progress = GoalProgressService(goals=repository, service=service)

    # Act
    await progress.on_run_terminal(_record(goal_id=goal.goal_id, status=RunStatus.COMPLETED))

    # Assert
    stored = await repository.get(goal.goal_id)
    assert stored is not None
    assert stored.status is GoalStatus.AWAITING_REVIEW
    assert notifier.ready == [goal.goal_id]


async def test_degraded_run_pauses_even_with_artifact() -> None:
    """Деградированный запуск — не успех: цель ждёт решения, а не ревью."""
    repository = InMemoryGoalRepository()
    service = GoalService(
        repository=repository,
        artifacts=_Artifacts({('variant-1', 'user-a', 1)}),
        conversations=InMemoryConversationRepository(),
        clock=lambda: _NOW,
        id_factory=lambda: 'goal_1',
    )
    goal = await _draft(repository, service)
    await service.attach_artifact(
        user_id='user-a',
        goal_id=goal.goal_id,
        artifact_type=GoalArtifactType.DOCUMENT,
        artifact_ref='variant-1',
        artifact_version=1,
    )
    progress = GoalProgressService(goals=repository, service=service)

    await progress.on_run_terminal(_record(goal_id=goal.goal_id, status=RunStatus.DEGRADED))

    stored = await repository.get(goal.goal_id)
    assert stored is not None
    assert stored.status is GoalStatus.PAUSED
    assert stored.blocking_reason == 'run_degraded'


async def test_unverified_artifact_pauses_instead_of_review() -> None:
    """Привязанная, но не подтверждённая ссылка не отправляет цель на ревью."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    goal = await _draft(repository, service)
    await service.attach_artifact(
        user_id='user-a',
        goal_id=goal.goal_id,
        artifact_type=GoalArtifactType.DOCUMENT,
        artifact_ref='variant-missing',
        artifact_version=1,
    )
    progress = GoalProgressService(goals=repository, service=service)

    await progress.on_run_terminal(_record(goal_id=goal.goal_id, status=RunStatus.COMPLETED))

    stored = await repository.get(goal.goal_id)
    assert stored is not None
    assert stored.status is GoalStatus.PAUSED
    assert stored.blocking_reason == 'no_artifact'


async def test_completed_run_without_artifact_pauses_goal() -> None:
    """Без артефакта цель не выдаёт себя за готовую."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    goal = await _draft(repository, service)
    progress = GoalProgressService(goals=repository, service=service)

    await progress.on_run_terminal(_record(goal_id=goal.goal_id, status=RunStatus.COMPLETED))

    stored = await repository.get(goal.goal_id)
    assert stored is not None
    assert stored.status is GoalStatus.PAUSED
    assert stored.blocking_reason == 'no_artifact'


async def test_failed_run_pauses_goal_with_run_reason() -> None:
    """Неуспешный запуск приостанавливает цель с причиной запуска."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    goal = await _draft(repository, service)
    progress = GoalProgressService(goals=repository, service=service)

    await progress.on_run_terminal(_record(goal_id=goal.goal_id, status=RunStatus.FAILED))

    stored = await repository.get(goal.goal_id)
    assert stored is not None
    assert stored.status is GoalStatus.PAUSED
    assert stored.blocking_reason == 'run_failed'


async def test_progress_ignores_run_without_goal() -> None:
    """Обычный ход не трогает цели."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    progress = GoalProgressService(goals=repository, service=service)

    await progress.on_run_terminal(_record(goal_id='', status=RunStatus.COMPLETED))

    assert await repository.list_for_user(user_id='user-a', limit=10) == ()


async def test_start_failure_pauses_goal() -> None:
    """Если приём хода не удался, цель не остаётся в running."""
    # Arrange
    repository = InMemoryGoalRepository()

    class _FailingAccept:
        async def execute(self, command: Any) -> Any:
            raise RuntimeError('worker unavailable')

    service = _service(repository)
    goal = await service.create(
        CreateGoalCommand(
            user_id='user-a',
            conversation_id='conv-1',
            agent_id='assistant',
            title='Вариант плана',
            result_contract='Подготовить вариант',
        )
    )
    start = StartGoalUseCase(goals=repository, service=service, accept_turn=_FailingAccept())  # ty: ignore[invalid-argument-type]  # тестовый двойник _FailingAccept

    # Act
    with contextlib.suppress(RuntimeError):
        await start.execute(user_id='user-a', user_role='user', goal_id=goal.goal_id)

    # Assert
    stored = await repository.get(goal.goal_id)
    assert stored is not None
    assert stored.status is GoalStatus.PAUSED
    assert stored.blocking_reason == 'start_failed'


async def test_start_goal_emits_run_with_goal_and_marks_running() -> None:
    """Старт передаёт goal_id в приём хода и переводит цель в running."""
    # Arrange
    repository = InMemoryGoalRepository()
    service = _service(repository)
    goal = await service.create(
        CreateGoalCommand(
            user_id='user-a',
            conversation_id='conv-1',
            agent_id='assistant',
            title='Вариант плана',
            result_contract='Подготовить вариант',
        )
    )
    accept = _AcceptTurn()
    start = StartGoalUseCase(goals=repository, service=service, accept_turn=accept)  # ty: ignore[invalid-argument-type]  # тестовый двойник _AcceptTurn

    # Act
    record = await start.execute(user_id='user-a', user_role='user', goal_id=goal.goal_id)

    # Assert
    assert record.goal_id == goal.goal_id
    assert accept.commands[0].execution_class == 'goal'
    assert accept.commands[0].idempotency_key == ''
    stored = await repository.get(goal.goal_id)
    assert stored is not None
    assert stored.status is GoalStatus.RUNNING


async def test_budget_charge_is_idempotent_and_counts_once() -> None:
    """Повторный финал не удваивает расход цели."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    goal = await _draft(repository, service)
    progress = GoalProgressService(goals=repository, service=service)

    await progress.on_run_terminal(
        _record(goal_id=goal.goal_id, status=RunStatus.COMPLETED), tokens=10, cost_usd=0.5, wall_sec=3
    )
    await progress.on_run_terminal(
        _record(goal_id=goal.goal_id, status=RunStatus.COMPLETED), tokens=10, cost_usd=0.5, wall_sec=3
    )

    stored = await repository.get(goal.goal_id)
    assert stored is not None
    assert stored.budget.consumed_tokens == 10
    assert stored.budget.consumed_cost_usd == 0.5
    assert stored.budget.consumed_wall_sec == 3


async def test_negative_cost_is_not_counted() -> None:
    """Отрицательная стоимость не уменьшает расход цели."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    goal = await _draft(repository, service)
    progress = GoalProgressService(goals=repository, service=service)

    await progress.on_run_terminal(
        _record(goal_id=goal.goal_id, status=RunStatus.COMPLETED),
        tokens=5,
        cost_usd=-3.0,
        wall_sec=1,
    )

    stored = await repository.get(goal.goal_id)
    assert stored is not None
    assert stored.budget.consumed_cost_usd == 0.0


async def test_repeated_terminal_does_not_advance_steps_again() -> None:
    """Повторная доставка того же финала не двигает шаги цели."""
    repository = InMemoryGoalRepository()
    starter = _Starter()
    service = _service(repository)
    goal = await service.create(
        CreateGoalCommand(
            user_id='user-a',
            conversation_id='conv-1',
            agent_id='assistant',
            title='Два шага',
            result_contract='Собрать',
            steps=('Первый', 'Второй'),
        )
    )
    await service.start(user_id='user-a', goal_id=goal.goal_id)
    progress = GoalProgressService(goals=repository, service=service, starter=starter)
    record = _record(goal_id=goal.goal_id, status=RunStatus.COMPLETED)

    await progress.on_run_terminal(record)
    await progress.on_run_terminal(record)

    assert starter.prompts == ['Второй']


async def test_start_rejects_exhausted_budget_for_running_goal() -> None:
    """Следующий запуск не выпускается при исчерпанном бюджете."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    goal = await _draft(repository, service)
    stored = await repository.get(goal.goal_id)
    assert stored is not None
    await repository.save(
        replace(stored, budget=GoalBudget(tokens=1, consumed_tokens=1)),
        expected_status=GoalStatus.RUNNING,
    )
    start = StartGoalUseCase(goals=repository, service=service, accept_turn=_AcceptTurn())  # ty: ignore[invalid-argument-type]  # тестовый двойник _AcceptTurn

    with pytest.raises(InvalidCommandError, match='Бюджет'):
        await start.execute(user_id='user-a', user_role='user', goal_id=goal.goal_id)


async def test_multi_step_goal_starts_next_run() -> None:
    """Шаг без артефакта передаёт управление следующему шагу, цель остаётся running."""
    repository = InMemoryGoalRepository()
    starter = _Starter()
    service = _service(repository)
    goal = await service.create(
        CreateGoalCommand(
            user_id='user-a',
            conversation_id='conv-1',
            agent_id='assistant',
            title='Собрать пакет',
            result_contract='Сравнить и подготовить',
            steps=('Изучить задачу', 'Подготовить документ'),
        )
    )
    await service.start(user_id='user-a', goal_id=goal.goal_id)
    progress = GoalProgressService(goals=repository, service=service, starter=starter)

    await progress.on_run_terminal(_record(goal_id=goal.goal_id, status=RunStatus.COMPLETED))

    stored = await repository.get(goal.goal_id)
    assert stored is not None
    assert stored.status is GoalStatus.RUNNING
    assert starter.prompts == ['Подготовить документ']


async def test_last_step_without_artifact_pauses_goal() -> None:
    """После последнего шага без артефакта цель приостанавливается."""
    repository = InMemoryGoalRepository()
    starter = _Starter()
    service = _service(repository)
    goal = await service.create(
        CreateGoalCommand(
            user_id='user-a',
            conversation_id='conv-1',
            agent_id='assistant',
            title='Один шаг',
            result_contract='Подготовить',
            steps=('Подготовить документ',),
        )
    )
    await service.start(user_id='user-a', goal_id=goal.goal_id)
    progress = GoalProgressService(goals=repository, service=service, starter=starter)

    await progress.on_run_terminal(_record(goal_id=goal.goal_id, status=RunStatus.COMPLETED))

    stored = await repository.get(goal.goal_id)
    assert stored is not None
    assert stored.status is GoalStatus.PAUSED
    assert stored.blocking_reason == 'no_artifact'
    assert starter.prompts == []


async def test_reconcile_pauses_stuck_goal_without_active_run() -> None:
    """Цель running без активного запуска старше порога приостанавливается."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    goal = await _draft(repository, service)
    # Сдвигаем updated_at в прошлое: сверка смотрит на давность изменения.
    stored = await repository.get(goal.goal_id)
    assert stored is not None
    await repository.save(
        replace(stored, updated_at=datetime(2026, 11, 18, 11, 0, tzinfo=UTC)),
        expected_status=GoalStatus.RUNNING,
    )
    reconcile = ReconcileStuckGoalsUseCase(
        goals=repository,
        runs=_Runs(None),  # ty: ignore[invalid-argument-type]  # тестовый двойник _Runs
        service=service,
        clock=lambda: _NOW,
    )

    changed = await reconcile.execute()

    assert changed == 1
    paused = await repository.get(goal.goal_id)
    assert paused is not None
    assert paused.status is GoalStatus.PAUSED
    assert paused.blocking_reason == 'run_lost'


async def test_reconcile_keeps_goal_with_active_run() -> None:
    """Живой запуск защищает цель от ложной паузы."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    goal = await _draft(repository, service)
    stored = await repository.get(goal.goal_id)
    assert stored is not None
    await repository.save(
        replace(stored, updated_at=datetime(2026, 11, 18, 11, 0, tzinfo=UTC)),
        expected_status=GoalStatus.RUNNING,
    )
    reconcile = ReconcileStuckGoalsUseCase(
        goals=repository,
        runs=_Runs(SimpleNamespace(run_id='run-1')),  # ty: ignore[invalid-argument-type]  # тестовый двойник _Runs
        service=service,
        clock=lambda: _NOW,
    )

    assert await reconcile.execute() == 0


async def test_user_reconcile_pauses_goal_after_interrupted_run() -> None:
    """Терминальный прерванный запуск сразу снимает «выполняется» с карточки."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    goal = await _draft(repository, service)
    progress = GoalProgressService(goals=repository, service=service)
    reconcile = ReconcileUserGoalsUseCase(
        goals=repository,
        runs=_Runs(None, _record(goal_id=goal.goal_id, status=RunStatus.INTERRUPTED)),  # ty: ignore[invalid-argument-type]  # тестовый двойник _Runs
        service=service,
        progress=progress,
    )

    changed = await reconcile.execute(user_id='user-a')

    stored = await repository.get(goal.goal_id)
    assert changed == 1
    assert stored is not None
    assert stored.status is GoalStatus.PAUSED
    assert stored.blocking_reason == 'run_interrupted'
    assert stored.budget.consumed_tokens == 0


async def test_user_reconcile_keeps_goal_with_active_run() -> None:
    """Живой запуск не даёт сверке закрыть цель."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    goal = await _draft(repository, service)
    reconcile = ReconcileUserGoalsUseCase(
        goals=repository,
        runs=_Runs(_record(goal_id=goal.goal_id, status=RunStatus.RUNNING), None),  # ty: ignore[invalid-argument-type]  # тестовый двойник _Runs
        service=service,
        progress=GoalProgressService(goals=repository, service=service),
    )

    assert await reconcile.execute(user_id='user-a') == 0
    stored = await repository.get(goal.goal_id)
    assert stored is not None
    assert stored.status is GoalStatus.RUNNING
