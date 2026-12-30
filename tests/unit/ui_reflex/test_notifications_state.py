"""Загрузка и действия колокольчика в `NotificationsState`."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast

from src.application.notifications.dto import NotificationCursor, NotificationPage
from src.domain.notification import Notification, NotificationArtifactType, NotificationKind
from src.ui_reflex.workspace.notifications_state import NotificationsState
from src.ui_reflex.workspace.sections.notifications import (
    load_notifications,
    mark_all_read,
    open_notification,
)

_NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def _workspace() -> NotificationsState:
    """Свежее состояние колокольчика."""
    return NotificationsState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах


def _notification(
    notification_id: str = 'ntf_1', *, kind: NotificationKind = NotificationKind.GOAL_READY
) -> Notification:
    """Уведомление цели для проверок."""
    artifact = NotificationArtifactType.GOAL
    return Notification(
        notification_id=notification_id,
        user_id='user-a',
        kind=kind,
        artifact_type=artifact,
        artifact_id='goal-1',
        created_at=_NOW,
    )


class _ListQuery:
    """Запрос списка с фиксированной страницей."""

    def __init__(self, page: NotificationPage) -> None:
        self.page = page
        self.calls: list[Any] = []

    async def execute(self, **kwargs: Any) -> NotificationPage:
        self.calls.append(kwargs)
        return self.page


class _CountQuery:
    """Счётчик с фиксированным значением."""

    def __init__(self, value: int) -> None:
        self.value = value

    async def execute(self, **_: Any) -> int:
        return self.value


class _Service:
    """Сервис отметок, запоминающий вызовы."""

    def __init__(self) -> None:
        self.marked: list[str] = []
        self.all_marked = 0

    async def mark_read(self, *, user_id: str, notification_id: str) -> bool:
        self.marked.append(notification_id)
        return True

    async def mark_all_read(self, *, user_id: str) -> int:
        self.all_marked += 1
        return 1


def _container(
    *,
    page: NotificationPage | None = None,
    unread: int = 0,
    service: _Service | None = None,
    fail: bool = False,
) -> Any:
    """Контейнер с прикладными запросами уведомлений."""

    class _Failing:
        async def execute(self, **_: Any) -> Any:
            raise RuntimeError('db down')

    list_query: Any = _Failing() if fail else _ListQuery(page or NotificationPage())
    count_query: Any = _Failing() if fail else _CountQuery(unread)
    return SimpleNamespace(
        list_notifications_query=list_query,
        count_unread_notifications_query=count_query,
        notification_service=service or _Service(),
    )


async def test_disabled_flag_hides_and_clears_list() -> None:
    """При выключенном флаге ничего не читается и state очищается."""
    # Arrange
    state = _workspace()
    state.notifications_enabled = False
    state.notifications = [{'notification_id': 'stale'}]

    # Act
    await load_notifications(state, _container(), user_id='user-a')

    # Assert
    assert state.notifications == []
    assert state.notifications_unread == 0


async def test_enabled_loads_page_counter_and_aria_label() -> None:
    """Страница и счётчик попадают в state, имя кнопки содержит число."""
    # Arrange
    state = _workspace()
    state.locale = 'ru'
    state.notifications_enabled = True
    page = NotificationPage(
        items=(_notification(),),
        next_cursor=NotificationCursor(created_at=_NOW, notification_id='ntf_1'),
    )

    # Act
    await load_notifications(state, _container(page=page, unread=2), user_id='user-a')

    # Assert
    assert state.notifications_unread == 2
    assert state.notifications_has_more is True
    assert state.notifications[0]['kind_label'] == 'Цель готова к проверке'
    assert state.notifications[0]['path'] == '/goals'
    assert '2' in state.notifications_aria


async def test_error_is_reported_without_breaking_state(caplog: Any) -> None:
    """Сбой запроса очищает устаревший счётчик и пишет WARNING без текстов."""
    # Arrange
    state = _workspace()
    state.locale = 'ru'
    state.notifications_enabled = True
    state.notifications_unread = 5
    state.notifications_label = '5 непрочитанных'
    state.notifications = [{'notification_id': 'stale'}]

    # Act
    with caplog.at_level('WARNING', logger='src.ui_reflex.workspace.sections.notifications'):
        await load_notifications(state, _container(fail=True), user_id='user-a')

    # Assert
    assert state.notifications_error is True
    assert state.notifications_loading is False
    assert state.notifications_unread == 0
    assert state.notifications == []
    assert state.notifications_aria == 'Не удалось загрузить уведомления.'
    assert any(record.levelname == 'WARNING' for record in caplog.records)


async def test_open_marks_read_and_returns_artifact_path() -> None:
    """Переход отмечает запись прочитанной и возвращает путь варианта."""
    # Arrange
    state = _workspace()
    state.locale = 'ru'
    state.notifications_enabled = True
    state.notifications = [
        {
            'notification_id': 'ntf_1',
            'kind_label': 'Цель готова к проверке',
            'created_label': '18.11 12:00',
            'path': '/goals',
            'is_read': 'false',
        }
    ]
    service = _Service()

    # Act
    path = await open_notification(
        state,
        _container(service=service, unread=0),
        user_id='user-a',
        notification_id='ntf_1',
    )

    # Assert
    assert path == '/goals'
    assert service.marked == ['ntf_1']
    assert state.notifications[0]['is_read'] == 'true'


async def test_open_unknown_notification_returns_empty_path_and_flags_missing() -> None:
    """Чужой или неизвестный идентификатор не открывает ничего и помечает пропажу."""
    state = _workspace()
    state.notifications_enabled = True

    path = await open_notification(state, _container(), user_id='user-a', notification_id='stranger')

    assert path == ''
    assert state.notifications_missing is True


async def test_open_does_not_fake_read_when_server_refused() -> None:
    """Отказ отметки не выдаёт запись за прочитанную: после reload она снова непрочитана."""
    # Arrange
    state = _workspace()
    state.locale = 'ru'
    state.notifications_enabled = True
    state.notifications = [
        {
            'notification_id': 'ntf_1',
            'kind_label': 'k',
            'created_label': 't',
            'path': '/goals',
            'is_read': 'false',
        }
    ]

    class _FailingService(_Service):
        async def mark_read(self, *, user_id: str, notification_id: str) -> bool:
            raise RuntimeError('db down')

    # Act
    path = await open_notification(
        state,
        _container(service=_FailingService(), unread=1),
        user_id='user-a',
        notification_id='ntf_1',
    )

    # Assert
    assert path == '/goals'
    assert state.notifications[0]['is_read'] == 'false'
    assert state.notifications_unread == 1


async def test_mark_all_read_updates_visible_state() -> None:
    """Массовая отметка обнуляет счётчик и снимает непрочитанные."""
    # Arrange
    state = _workspace()
    state.locale = 'ru'
    state.notifications_enabled = True
    state.notifications_unread = 1
    state.notifications = [
        {'notification_id': 'ntf_1', 'kind_label': 'k', 'created_label': 't', 'path': '/goals', 'is_read': 'false'}
    ]
    service = _Service()

    # Act
    await mark_all_read(state, _container(service=service), user_id='user-a')

    # Assert
    assert service.all_marked == 1
    assert state.notifications_unread == 0
    assert state.notifications[0]['is_read'] == 'true'


async def test_mark_all_failure_shows_own_error_and_keeps_unread() -> None:
    """Отказ массовой отметки не маскируется под ошибку загрузки и не врёт о прочтении."""
    # Arrange
    state = _workspace()
    state.locale = 'ru'
    state.notifications_enabled = True
    state.notifications_unread = 1
    state.notifications = [
        {'notification_id': 'ntf_1', 'kind_label': 'k', 'created_label': 't', 'path': '/goals', 'is_read': 'false'}
    ]

    class _Failing(_Service):
        async def mark_all_read(self, *, user_id: str) -> int:
            raise RuntimeError('db down')

    # Act
    await mark_all_read(state, _container(service=_Failing()), user_id='user-a')

    # Assert
    assert state.notifications_action_error is True
    assert state.notifications_error is False
    assert state.notifications_unread == 1
    assert state.notifications[0]['is_read'] == 'false'


def test_reset_notifications_clears_identity_bound_fields() -> None:
    """Смена principal не оставляет персональных метаданных в state."""
    state = _workspace()
    state.notifications = [{'notification_id': 'ntf_1'}]
    state.notifications_unread = 3
    state.notifications_aria = 'Уведомления: 3 непрочитанных'

    state.reset_content()

    assert state.locale == 'ru'
    assert state.notifications == []
    assert state.notifications_unread == 0
    assert state.notifications_aria == ''


async def test_memory_revision_notification_opens_history_tab() -> None:
    """Уведомление о ревизии памяти ведёт в историю с выбранной ревизией."""
    # Arrange
    state = _workspace()
    state.locale = 'ru'
    state.notifications_enabled = True
    memory_item = Notification(
        notification_id='ntf_mem',
        user_id='user-a',
        kind=NotificationKind.MEMORY_UPDATED,
        artifact_type=NotificationArtifactType.MEMORY_REVISION,
        artifact_id='7',
        created_at=_NOW,
    )
    page = NotificationPage(items=(memory_item,), next_cursor=None)

    # Act
    await load_notifications(state, _container(page=page, unread=1), user_id='user-a')

    # Assert
    assert state.notifications[0]['kind_label'] == 'Память обновлена'
    assert state.notifications[0]['path'] == '/memory?tab=history&revision=7'


async def test_unknown_artifact_kind_does_not_invent_path() -> None:
    """Неизвестный тип артефакта не даёт угаданного маршрута."""
    # Arrange
    state = _workspace()
    state.locale = 'ru'
    state.notifications_enabled = True
    unknown_item = SimpleNamespace(
        notification_id='ntf_unknown',
        user_id='user-a',
        kind=SimpleNamespace(value='goal.ready'),
        artifact_type=SimpleNamespace(value='unknown_artifact'),
        artifact_id='1',
        created_at=_NOW,
        is_read=False,
    )
    page = cast('Any', NotificationPage)(items=(unknown_item,), next_cursor=None)

    # Act
    await load_notifications(state, _container(page=page, unread=0), user_id='user-a')

    # Assert
    assert state.notifications[0]['path'] == ''


async def test_skill_proposal_notifications_route_to_skills_tab() -> None:
    """Уведомления куратора скиллов ведут во вкладку «Скиллы» с выбранным предложением."""
    # Arrange
    state = _workspace()
    state.locale = 'ru'
    state.notifications_enabled = True
    proposal_id = '11111111-1111-4111-8111-111111111111'
    ready = Notification(
        notification_id='ntf_skill_ready',
        user_id='user-a',
        kind=NotificationKind.SKILL_PROPOSAL_READY,
        artifact_type=NotificationArtifactType.SKILL_PROPOSAL,
        artifact_id=proposal_id,
        created_at=_NOW,
    )
    applied = Notification(
        notification_id='ntf_skill_auto',
        user_id='user-a',
        kind=NotificationKind.SKILL_AUTO_APPLIED,
        artifact_type=NotificationArtifactType.SKILL_PROPOSAL,
        artifact_id=proposal_id,
        created_at=_NOW,
    )
    page = NotificationPage(items=(ready, applied), next_cursor=None)

    # Act
    await load_notifications(state, _container(page=page, unread=2), user_id='user-a')

    # Assert
    assert state.notifications[0]['kind_label'] == 'Куратор предлагает изменение скилла'
    assert state.notifications[1]['kind_label'] == 'Скилл обновлён автоматически'
    expected = f'/memory?tab=skills&proposal={proposal_id}'
    assert state.notifications[0]['path'] == expected
    assert state.notifications[1]['path'] == expected


async def test_skill_proposal_notification_opens_selected_proposal_path() -> None:
    """Переход по уведомлению возвращает адрес предложения, не раскрывая чужих."""
    # Arrange
    state = _workspace()
    state.locale = 'en'
    state.notifications_enabled = True
    ready = Notification(
        notification_id='ntf_skill_ready',
        user_id='user-a',
        kind=NotificationKind.SKILL_PROPOSAL_READY,
        artifact_type=NotificationArtifactType.SKILL_PROPOSAL,
        artifact_id='proposal-7',
        created_at=_NOW,
    )
    container = _container(page=NotificationPage(items=(ready,), next_cursor=None), unread=1)

    # Act
    await load_notifications(state, container, user_id='user-a')
    path = await open_notification(state, container, user_id='user-a', notification_id='ntf_skill_ready')

    # Assert
    assert path == '/memory?tab=skills&proposal=proposal-7'
    assert state.notifications[0]['kind_label'] == 'Skill curator proposed a change'


async def test_subagent_task_notification_routes_to_task_card_with_owner_scope() -> None:
    """Уведомление о фоновой задаче ведёт на карточку и не раскрывает чужой id."""
    # Arrange
    state = _workspace()
    state.locale = 'ru'
    state.notifications_enabled = True
    task_notification = Notification(
        notification_id='subagent-task-ready-task-1-1',
        user_id='user-a',
        kind=NotificationKind.SUBAGENT_TASK_READY,
        artifact_type=NotificationArtifactType.SUBAGENT_TASK,
        artifact_id='task 1',
        created_at=_NOW,
    )
    page = NotificationPage(items=(task_notification,))
    service = _Service()

    # Act
    await load_notifications(state, _container(page=page, unread=1, service=service), user_id='user-a')
    path = await open_notification(
        state,
        _container(service=service, unread=0),
        user_id='user-a',
        notification_id='subagent-task-ready-task-1-1',
    )
    foreign_state = _workspace()
    foreign_state.locale = 'ru'
    foreign_state.notifications_enabled = True
    foreign = await open_notification(
        foreign_state,
        _container(service=service, unread=0),
        user_id='user-b',
        notification_id='subagent-task-ready-task-1-1',
    )

    # Assert
    assert state.notifications[0]['kind_label'] == 'Фоновая задача завершена'
    assert path == '/chat?task=task%201'
    assert foreign == ''
    assert foreign_state.notifications_missing is True
    assert service.marked == ['subagent-task-ready-task-1-1']
    assert state.notifications[0]['is_read'] == 'true'
