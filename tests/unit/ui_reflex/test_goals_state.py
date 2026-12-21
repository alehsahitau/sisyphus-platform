"""Экран целей: загрузка, создание и решение в `GoalsState`."""

from __future__ import annotations

import inspect
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from tests.support.storage.goals_store import InMemoryGoalRepository

from src.application.goals.queries import ListGoalsQuery
from src.domain.goal import Goal, GoalArtifactType, GoalStatus
from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.workspace import goals_state as goals_state_module
from src.ui_reflex.workspace.goals_state import GoalsState
from src.ui_reflex.workspace.sections.goals import create_goal, decide_goal, load_goals
from src.ui_reflex.workspace.state import WorkspaceState

if TYPE_CHECKING:
    from src.application.goals.dto import CreateGoalCommand

_NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def _workspace() -> GoalsState:
    """Свежее состояние целей."""
    return GoalsState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах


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

    await load_goals(state, SimpleNamespace(list_goals_query=_Failing()), user_id='user-a')  # ty: ignore[invalid-argument-type]  # тестовый двойник SimpleNamespace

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
    assert service.created[0].agent_id == 'assistant'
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
    state.goal_steps = '  Изучить задачу  \n\nПодготовить документ\n'

    # Act
    created = await create_goal(state, _container(InMemoryGoalRepository(), service), user_id='user-a')

    # Assert
    assert created is True
    assert service.created[0].steps == ('Изучить задачу', 'Подготовить документ')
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


class _Principal:
    """Подтверждённый principal для event-обработчиков состояния."""

    def __init__(self, user_id: str, *, role: str = 'user', locale: str = 'ru') -> None:
        self._user_id = user_id
        self.role = role
        self.locale = locale

    async def ensure_valid(self) -> str:
        return self._user_id


class _Recorder:
    """Сценарий-заглушка с записью аргументов вызова."""

    def __init__(self, value: Any = None) -> None:
        self._value = value
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self._value


class _GetGoal:
    """Запрос цели по идентификатору."""

    def __init__(self, goal: Goal) -> None:
        self._goal = goal
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Goal:
        self.calls.append(kwargs)
        return self._goal


class _FailingGoals(_Goals):
    """Сервис целей, отвергающий решения и отмену."""

    async def accept(self, *, user_id: str, goal_id: str) -> Goal:
        del user_id, goal_id
        raise RuntimeError('boom')

    async def reject(self, *, user_id: str, goal_id: str, reason: str) -> Goal:
        del user_id, goal_id, reason
        raise RuntimeError('boom')

    async def cancel(self, *, user_id: str, goal_id: str) -> Goal:
        del user_id, goal_id
        raise RuntimeError('boom')


def _install_state(
    monkeypatch: pytest.MonkeyPatch,
    *,
    user_id: str = 'user-a',
    role: str = 'user',
    locale: str = 'ru',
    workspace: Any = None,
) -> None:
    """Подменить `get_state`: principal и, при необходимости, раздел workspace."""
    principal = _Principal(user_id, role=role, locale=locale)

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is PrincipalState:
            return principal
        if cls is WorkspaceState and workspace is not None:
            return workspace
        raise LookupError('нет соседнего состояния в этом тесте')

    monkeypatch.setattr(GoalsState, 'get_state', _get_state)


def _install_container(monkeypatch: pytest.MonkeyPatch, container: Any) -> None:
    monkeypatch.setattr(goals_state_module, 'get_app_container', lambda: container)


def _forbid_container(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom() -> Any:
        raise AssertionError('handler без principal не должен обращаться к контейнеру')

    monkeypatch.setattr(goals_state_module, 'get_app_container', _boom)


def _event_container(
    repository: InMemoryGoalRepository | None = None,
    *,
    service: _Goals | None = None,
    start: Any = None,
    get_goal: Any = None,
) -> Any:
    """Контейнер с прикладной поверхностью для event-обработчиков целей."""
    container = _container(repository or InMemoryGoalRepository(), service)
    container.start_goal_use_case = start or _Recorder()
    container.get_goal_query = get_goal or _GetGoal(_goal())
    container.get_active_run_query = _Recorder(None)
    container.cancel_run_use_case = _Recorder(None)
    return container


async def _drain(result: Any) -> list[Any]:
    """Выполнить handler (обычный/async/генератор) до конца."""
    if inspect.isasyncgen(result):
        return [event async for event in result]
    if inspect.isawaitable(result):
        return [await result]
    return [result]


async def test_load_goals_event_loads_for_confirmed_principal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Событие загрузки читает список через контейнер и обновляет locale."""
    # Arrange
    repository = InMemoryGoalRepository()
    await repository.create(_goal())
    state = _workspace()
    state.locale = 'ru'
    _install_state(monkeypatch, user_id='user-a', locale='en')
    _install_container(monkeypatch, _event_container(repository))

    # Act
    await _drain(state.load_goals())

    # Assert
    assert [row['goal_id'] for row in state.goals] == ['goal_1']
    assert state.locale == 'en'


@pytest.mark.parametrize(
    ('handler', 'args'),
    [
        ('load_goals', ()),
        ('poll_goals', ()),
        ('create_goal', ()),
        ('start_goal', ('goal_1',)),
        ('accept_goal', ('goal_1',)),
        ('reject_goal', ('goal_1',)),
        ('cancel_goal', ('goal_1',)),
    ],
)
async def test_goals_handlers_without_principal_never_touch_container(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
    args: tuple[Any, ...],
) -> None:
    """Без подтверждённого principal ни один обработчик не доходит до контейнера."""
    # Arrange
    state = _workspace()
    state.goal_title = 'Вариант плана'
    state.goal_contract = 'Подготовить вариант'
    _install_state(
        monkeypatch,
        user_id='',
        workspace=SimpleNamespace(section='goals'),
    )
    _forbid_container(monkeypatch)

    # Act
    await _drain(getattr(state, handler)(*args))

    # Assert
    assert state.goal_action_id == ''
    assert state.goal_notice == ''


async def test_poll_goals_skips_outside_goals_section(monkeypatch: pytest.MonkeyPatch) -> None:
    """Опрос на другом разделе не читает список целей."""
    # Arrange
    state = _workspace()
    _install_state(monkeypatch, workspace=SimpleNamespace(section='memory'))
    _forbid_container(monkeypatch)

    # Act
    await _drain(state.poll_goals())

    # Assert
    assert state.goals == []


async def test_poll_goals_reloads_inside_goals_section(monkeypatch: pytest.MonkeyPatch) -> None:
    """На открытом разделе «Цели» опрос перечитывает карточки."""
    # Arrange
    repository = InMemoryGoalRepository()
    await repository.create(_goal())
    state = _workspace()
    _install_state(monkeypatch, workspace=SimpleNamespace(section='goals'))
    _install_container(monkeypatch, _event_container(repository))

    # Act
    await _drain(state.poll_goals())

    # Assert
    assert [row['goal_id'] for row in state.goals] == ['goal_1']


async def test_create_goal_event_reloads_list_and_clears_form(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Событие создания сохраняет цель, очищает форму и перечитывает список."""
    # Arrange
    repository = InMemoryGoalRepository()
    await repository.create(_goal())
    service = _Goals()
    state = _workspace()
    state.goal_title = 'Вариант плана'
    state.goal_contract = 'Подготовить вариант'
    _install_state(monkeypatch)
    _install_container(monkeypatch, _event_container(repository, service=service))

    # Act
    await _drain(state.create_goal())

    # Assert
    assert service.created[0].title == 'Вариант плана'
    assert state.goal_title == ''
    assert state.goal_contract == ''
    assert state.goal_notice == 'Цель создана.'
    assert [row['goal_id'] for row in state.goals] == ['goal_1']


async def test_start_goal_yields_blocking_frame_and_clears_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Первый кадр держит блокировку кнопки, затем действие снимается."""
    # Arrange
    repository = InMemoryGoalRepository()
    await repository.create(_goal())
    start = _Recorder(None)
    state = _workspace()
    _install_state(monkeypatch, role='admin')
    _install_container(monkeypatch, _event_container(repository, start=start))

    # Act
    stream = state.start_goal(' goal_1 ')
    first = await anext(stream)
    during = state.goal_action_id
    rest = [event async for event in stream]

    # Assert
    assert first is None
    assert during == 'goal_1'
    assert rest == []
    assert state.goal_action_id == ''
    assert start.calls == [{'user_id': 'user-a', 'user_role': 'admin', 'goal_id': 'goal_1'}]
    assert state.goal_notice == 'Цель запущена: результат появится для проверки.'


async def test_start_goal_clears_action_when_section_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Исключение сценария не оставляет кнопку заблокированной."""

    async def _boom(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise RuntimeError('boom')

    # Arrange
    state = _workspace()
    _install_state(monkeypatch)
    _install_container(monkeypatch, _event_container())
    monkeypatch.setattr(goals_state_module, 'start_goal_section', _boom)

    # Act
    stream = state.start_goal('goal_1')
    first = await anext(stream)
    with pytest.raises(RuntimeError, match='boom'):
        await anext(stream)

    # Assert
    assert first is None
    assert state.goal_action_id == ''


@pytest.mark.parametrize('handler', ['accept_goal', 'reject_goal', 'cancel_goal'])
async def test_goal_action_errors_show_notice_and_reset_action(
    monkeypatch: pytest.MonkeyPatch,
    handler: str,
) -> None:
    """Отказ решения или отмены показывает ошибку и снимает блокировку карточки."""
    # Arrange
    state = _workspace()
    container = _event_container(service=_FailingGoals(), get_goal=_GetGoal(_goal()))
    _install_state(monkeypatch)
    _install_container(monkeypatch, container)

    # Act
    events = await _drain(getattr(state, handler)(' goal_1 '))

    # Assert
    assert events == [None]
    assert state.goal_action_id == ''
    assert state.goal_notice_kind == 'error'
    assert state.goal_notice == 'Действие не выполнено. Повторите позже.'
