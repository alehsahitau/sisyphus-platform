"""Цель: переходы, проверка артефакта, владение и бюджет."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from tests.support.storage import InMemoryConversationRepository
from tests.support.storage.goals_store import InMemoryGoalRepository

from src.application.conversations.dto import ConversationRecord
from src.application.errors import ForbiddenError, InvalidCommandError, NotFoundError, VersionConflictError
from src.application.goals.dto import CreateGoalCommand
from src.application.goals.queries import GetGoalQuery, ListGoalsQuery
from src.application.goals.service import GoalService
from src.domain.goal import Goal, GoalArtifactType, GoalBudget, GoalStatus, GoalTransitionError

_NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


class _Artifacts:
    """Проверка артефакта: известный набор ссылок владельца."""

    def __init__(self, *, known: set[tuple[str, str, int]] | None = None) -> None:
        self.known = known or set()

    async def exists(self, *, user_id: str, artifact_type: GoalArtifactType, artifact_ref: str, version: int) -> bool:
        return (artifact_ref, user_id, version) in self.known


def _service(
    repository: InMemoryGoalRepository,
    artifacts: _Artifacts | None = None,
    conversations: InMemoryConversationRepository | None = None,
) -> GoalService:
    counter = iter(range(1, 1000))
    return GoalService(
        repository=repository,
        artifacts=artifacts or _Artifacts(),
        conversations=conversations or InMemoryConversationRepository(),
        clock=lambda: _NOW,
        id_factory=lambda: f'goal_{next(counter)}',
    )


def _command(**overrides: object) -> CreateGoalCommand:
    values: dict[str, object] = {
        'user_id': 'user-a',
        'conversation_id': 'conv-1',
        'agent_id': 'assistant',
        'title': 'Вариант плана под ML Engineer',
        'result_contract': 'Подготовить вариант на подтверждённых фактах',
        'profile_version': 3,
    }
    values.update(overrides)
    return CreateGoalCommand(**values)  # ty: ignore[invalid-argument-type]  # динамический payload теста


async def test_create_requires_complete_card() -> None:
    """Пустое поле карточки — отказ, а не цель без контракта."""
    service = _service(InMemoryGoalRepository())

    with pytest.raises(InvalidCommandError, match='не полностью'):
        await service.create(_command(title=''))


async def test_one_open_goal_per_conversation() -> None:
    """Вторая открытая цель в том же разговоре отклоняется."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    await service.create(_command())

    with pytest.raises(VersionConflictError, match='открытая цель'):
        await service.create(_command(title='Вторая цель'))


async def test_foreign_goal_is_not_confirmed() -> None:
    """Чужой идентификатор даёт единый отказ и не раскрывает существование."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    goal = await service.create(_command())

    with pytest.raises(NotFoundError):
        await service.start(user_id='user-b', goal_id=goal.goal_id)
    with pytest.raises(NotFoundError):
        await GetGoalQuery(goals=repository).execute(user_id='user-b', goal_id=goal.goal_id)


async def test_create_rejects_foreign_conversation() -> None:
    """Цель нельзя привязать к чужому существующему разговору."""
    repository = InMemoryGoalRepository()
    conversations = InMemoryConversationRepository()
    await conversations.upsert(
        ConversationRecord(conversation_id='conv-1', user_id='user-a', thread_id='conv-1', title='Чат'),
        now=_NOW,
    )
    service = _service(repository, conversations=conversations)

    with pytest.raises(ForbiddenError, match='другому пользователю'):
        await service.create(_command(user_id='user-b', conversation_id='conv-1'))

    assert await repository.list_for_user(user_id='user-a', limit=10) == ()
    assert await repository.list_for_user(user_id='user-b', limit=10) == ()


async def test_review_requires_verified_artifact() -> None:
    """Без артефакта и без подтверждения хранилища цель не уходит на ревью."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    goal = await service.create(_command())
    await service.start(user_id='user-a', goal_id=goal.goal_id)

    with pytest.raises(InvalidCommandError, match='артефакта'):
        await service.submit_for_review(user_id='user-a', goal_id=goal.goal_id)

    await service.attach_artifact(
        user_id='user-a',
        goal_id=goal.goal_id,
        artifact_type=GoalArtifactType.DOCUMENT,
        artifact_ref='variant-1',
        artifact_version=1,
    )
    with pytest.raises(InvalidCommandError, match='не найден'):
        await service.submit_for_review(user_id='user-a', goal_id=goal.goal_id)


async def test_accept_after_review_completes_goal() -> None:
    """Завершение возможно только из ревью и только владельцем."""
    repository = InMemoryGoalRepository()
    service = _service(repository, _Artifacts(known={('variant-1', 'user-a', 2)}))
    goal = await service.create(_command())
    await service.start(user_id='user-a', goal_id=goal.goal_id)
    await service.attach_artifact(
        user_id='user-a',
        goal_id=goal.goal_id,
        artifact_type=GoalArtifactType.DOCUMENT,
        artifact_ref='variant-1',
        artifact_version=2,
    )
    await service.submit_for_review(user_id='user-a', goal_id=goal.goal_id)
    completed = await service.accept(user_id='user-a', goal_id=goal.goal_id)

    assert completed.status is GoalStatus.COMPLETED
    assert completed.decided_at == _NOW


async def test_reject_requires_reason_and_is_terminal() -> None:
    """Отказ фиксирует причину; завершённая цель не меняется."""
    repository = InMemoryGoalRepository()
    service = _service(repository, _Artifacts(known={('variant-1', 'user-a', 1)}))
    goal = await service.create(_command())
    await service.start(user_id='user-a', goal_id=goal.goal_id)
    await service.attach_artifact(
        user_id='user-a',
        goal_id=goal.goal_id,
        artifact_type=GoalArtifactType.DOCUMENT,
        artifact_ref='variant-1',
        artifact_version=1,
    )
    await service.submit_for_review(user_id='user-a', goal_id=goal.goal_id)
    rejected = await service.reject(user_id='user-a', goal_id=goal.goal_id, reason='не тот тон')

    assert rejected.status is GoalStatus.REJECTED
    assert rejected.blocking_reason == 'не тот тон'


async def test_domain_rejects_illegal_transition_and_partial_artifact() -> None:
    """Агрегат не пускает завершение из running и частичную ссылку на артефакт."""
    goal = Goal(
        goal_id='goal_1',
        user_id='user-a',
        conversation_id='conv-1',
        agent_id='agent',
        title='t',
        result_contract='r',
    )
    with pytest.raises(GoalTransitionError):
        goal.with_status(GoalStatus.COMPLETED)
    with pytest.raises(ValueError, match='частично'):
        Goal(
            goal_id='goal_2',
            user_id='user-a',
            conversation_id='conv-2',
            agent_id='agent',
            title='t',
            result_contract='r',
            artifact_type=GoalArtifactType.DOCUMENT,
        )


async def test_exhausted_budget_blocks_start() -> None:
    """Исчерпанный бюджет не даёт выпустить следующий запуск."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    goal = await service.create(_command())
    repository._items[goal.goal_id] = replace(goal, budget=GoalBudget(tokens=10, consumed_tokens=10))

    with pytest.raises(InvalidCommandError, match='Бюджет'):
        await service.start(user_id='user-a', goal_id=goal.goal_id)


async def test_artifact_removed_rejection_is_terminal() -> None:
    """Отказ из-за удалённого артефакта не даёт новой итерации."""
    goal = Goal(
        goal_id='goal_1',
        user_id='user-a',
        conversation_id='conv-1',
        agent_id='agent',
        title='t',
        result_contract='r',
        status=GoalStatus.REJECTED,
        blocking_reason='artifact_removed',
    )

    assert goal.is_terminal is True
    with pytest.raises(GoalTransitionError, match='удалён'):
        goal.with_status(GoalStatus.DRAFT)


async def test_list_returns_only_owner_goals() -> None:
    """Список ограничен владельцем."""
    repository = InMemoryGoalRepository()
    service = _service(repository)
    await service.create(_command())
    await service.create(_command(user_id='user-b', conversation_id='conv-2'))

    assert len(await ListGoalsQuery(goals=repository).execute(user_id='user-a')) == 1
    assert len(await ListGoalsQuery(goals=repository).execute(user_id='user-b')) == 1
