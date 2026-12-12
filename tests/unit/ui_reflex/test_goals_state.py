"""Экран целей: загрузка, создание и решение в `GoalsState`."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from tests.support.storage.goals_store import InMemoryGoalRepository

from src.application.goals.queries import ListGoalsQuery
from src.domain.goal import Goal, GoalArtifactType, GoalStatus
from src.ui_reflex.workspace.goals_state import GoalsState
from src.ui_reflex.workspace.sections.goals import create_goal, decide_goal, load_goals

if TYPE_CHECKING:
    from src.application.goals.dto import CreateGoalCommand

_NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def _workspace() -> GoalsState:
    """Свежее состояние целей."""
    return GoalsState(_reflex_internal_init=True, init_substates=False)  # type: ignore[call-arg]


def test_goals_state_reset_content_clears_identity_fields() -> None:
    """Смена/утрата principal не оставляет чужие цели и сообщения."""
    state = _workspace()
    state.goals = [{'goal_id': 'goal-1'}]
    state.goals_loading = True
    state.goal_title = 'Цель'
    state.goal_contract = 'Результат'
    state.goal_steps = 'шаг'
    state.goal_notice = 'старое'
    state.goal_notice_kind = 'error'
    state.goal_action_id = 'goal-1'

    state.reset_content()

    assert state.goals == []
    assert state.goals_loading is False
    assert state.goal_title == ''
    assert state.goal_contract == ''
    assert state.goal_steps == ''
    assert state.goal_notice == ''
    assert state.goal_notice_kind == 'info'
    assert state.goal_action_id == ''


def test_goals_state_clear_notice_preserves_list() -> None:
    """Уход из раздела сбрасывает только сообщение."""
    state = _workspace()
    state.goals = [{'goal_id': 'goal-1'}]
    state.goal_notice = 'ошибка'
    state.goal_notice_kind = 'error'

    state.clear_notice()

    assert state.goals == [{'goal_id': 'goal-1'}]
    assert state.goal_notice == ''
    assert state.goal_notice_kind == 'info'


def _goal(*, user_id: str = 'user-a', status: GoalStatus = GoalStatus.DRAFT) -> Goal:
    """Цель для проверок."""
    return Goal(
        goal_id='goal_1',
        user_id=user_id,
        conversation_id='conv-1',
        agent_id='assistant',
        title='Подготовить документ',
        result_contract='Собрать и проверить',
        status=status,
        artifact_type=GoalArtifactType.DOCUMENT if status is GoalStatus.AWAITING_REVIEW else None,
        artifact_ref='doc-1' if status is GoalStatus.AWAITING_REVIEW else '',
        artifact_version=2 if status is GoalStatus.AWAITING_REVIEW else 0,
        created_at=_NOW,
        updated_at=_NOW,
    )


class _Goals:
    """Фейковый сервис целей с записью вызовов."""

    def __init__(self) -> None:
        self.created: list[CreateGoalCommand] = []
        self.decisions: list[tuple[str, bool]] = []

    async def create(self, command: CreateGoalCommand) -> Goal:
        self.created.append(command)
        return _goal()

    async def accept(self, *, user_id: str, goal_id: str) -> Goal:
        self.decisions.append((goal_id, True))
        return _goal(status=GoalStatus.COMPLETED)

    async def reject(self, *, user_id: str, goal_id: str, reason: str) -> Goal:
        self.decisions.append((goal_id, False))
        return _goal(status=GoalStatus.REJECTED)


class _Reconcile:
    """Сверка целей перед чтением списка: в тестах ничего не меняет."""

    async def execute(self, *, user_id: str, limit: int = 50) -> int:
        return 0


def _container(repository: InMemoryGoalRepository, service: _Goals | None = None) -> Any:
    """Контейнер с запросом списка, сервисом и сверкой целей."""
    return SimpleNamespace(
        list_goals_query=ListGoalsQuery(goals=repository),
        goal_service=service or _Goals(),
        reconcile_user_goals_use_case=_Reconcile(),
    )


async def test_load_goals_maps_status_artifact_and_actions() -> None:
    """Строка цели содержит статус, путь артефакта и доступные действия."""
    # Arrange
    repository = InMemoryGoalRepository()
    await repository.create(_goal(status=GoalStatus.AWAITING_REVIEW))
    state = _workspace()
    state.locale = 'ru'

    # Act
    await load_goals(state, _container(repository), user_id='user-a')

    # Assert
    assert state.goals_loading is False
    row = state.goals[0]
    assert row['status_label'] == 'ждёт проверки'
    assert row['status_key'] == 'awaiting_review'
    assert 'artifact_path' not in row
    assert row['can_decide'] == 'true'
    assert row['can_start'] == 'false'


@pytest.mark.parametrize('status', [GoalStatus.REJECTED, GoalStatus.DEGRADED])
async def test_rejected_and_degraded_goals_offer_cancel(status: GoalStatus) -> None:
    """Домен разрешает отмену после отказа: карточка не держит копию правил."""
    # Arrange
    repository = InMemoryGoalRepository()
    await repository.create(_goal(status=status))
    state = _workspace()
    state.locale = 'ru'

    # Act
    await load_goals(state, _container(repository), user_id='user-a')

    # Assert
    assert state.goals[0]['can_cancel'] == 'true'


async def test_load_goals_error_keeps_screen_alive() -> None:
    """Сбой списка не роняет экран, а показывает причину."""
    state = _workspace()
    state.locale = 'ru'

    class _Failing:
        async def execute(self, **_: Any) -> Any:
            raise RuntimeError('db down')

    await load_goals(state, SimpleNamespace(list_goals_query=_Failing()), user_id='user-a')  # type: ignore[arg-type]

    assert state.goals == []
    assert state.goal_notice_kind == 'error'
    assert state.goal_notice == 'Не удалось загрузить цели.'


async def test_create_goal_requires_fields_and_clears_form() -> None:
    """Пустая форма не создаёт цель; заполненная — очищает поля."""
    # Arrange
    repository = InMemoryGoalRepository()
    service = _Goals()
    state = _workspace()
    state.locale = 'ru'
    state.goal_title = 'Подготовить документ'
    state.goal_contract = 'Собрать и проверить'

    # Act
    created = await create_goal(state, _container(repository, service), user_id='user-a')

    # Assert
    assert created is True
    assert service.created[0].title == 'Подготовить документ'
    assert state.goal_title == ''
    assert state.goal_contract == ''
    assert state.goal_notice == 'Цель создана.'


async def test_create_goal_parses_steps_and_clears_field() -> None:
    """Шаги разбираются по строкам, пустые отбрасываются, поле очищается."""
    # Arrange
    service = _Goals()
    state = _workspace()
    state.locale = 'ru'
    state.goal_title = 'Пакет документов'
    state.goal_contract = 'Собрать и проверить'
    state.goal_steps = '  Изучить профиль  \n\nПодготовить документ\n'

    # Act
    created = await create_goal(state, _container(InMemoryGoalRepository(), service), user_id='user-a')

    # Assert
    assert created is True
    assert service.created[0].steps == ('Изучить профиль', 'Подготовить документ')
    assert state.goal_steps == ''


async def test_create_goal_without_contract_is_rejected() -> None:
    """Неполная карточка не уходит в сценарий."""
    service = _Goals()
    state = _workspace()
    state.locale = 'ru'
    state.goal_title = 'Только название'

    created = await create_goal(state, _container(InMemoryGoalRepository(), service), user_id='user-a')

    assert created is False
    assert service.created == []
    assert state.goal_notice == 'Заполните название и результат цели.'


async def test_decide_goal_accepts_and_rejects() -> None:
    """Решение передаёт намерение в сервис и обновляет подпись."""
    # Arrange
    service = _Goals()
    state = _workspace()
    state.locale = 'ru'
    container = _container(InMemoryGoalRepository(), service)

    # Act
    await decide_goal(state, container, user_id='user-a', goal_id='goal_1', accept=True)
    accepted = state.goal_notice
    await decide_goal(
        state,
        container,
        user_id='user-a',
        goal_id='goal_1',
        accept=False,
        reason='rejected_by_user',
    )

    # Assert
    assert service.decisions == [('goal_1', True), ('goal_1', False)]
    assert accepted == 'Результат принят.'
    assert state.goal_notice == 'Результат отклонён.'
