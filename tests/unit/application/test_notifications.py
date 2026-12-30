"""Уведомления: доменные инварианты, публикация, прочтение и владение."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import cast

import pytest
from tests.support.storage.notifications_store import InMemoryNotificationRepository

from src.application.errors import InvalidCommandError
from src.application.notifications.queries import CountUnreadNotificationsQuery, ListNotificationsQuery
from src.application.notifications.service import NotificationPolicy, NotificationService
from src.domain.notification import Notification, NotificationArtifactType, NotificationKind

_NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
_ENABLED = NotificationPolicy(enabled=True)
_DISABLED = NotificationPolicy(enabled=False)


class _OtherArtifact(StrEnum):
    """Артефакт другого домена: пара с `goal.ready` недопустима."""

    DOCUMENT = 'document'


def _service(store: InMemoryNotificationRepository, *, policy: NotificationPolicy = _ENABLED) -> NotificationService:
    """Сервис с детерминированными временем и идентификаторами."""
    counter = iter(range(1, 1000))
    return NotificationService(
        store=store,
        policy=policy,
        clock=lambda: _NOW,
        id_factory=lambda: f'ntf_{next(counter)}',
    )


def _notification(
    notification_id: str,
    *,
    user_id: str = 'user-a',
    created_at: datetime | None = None,
) -> Notification:
    """Уведомление цели для проверок."""
    return Notification(
        notification_id=notification_id,
        user_id=user_id,
        kind=NotificationKind.GOAL_READY,
        artifact_type=NotificationArtifactType.GOAL,
        artifact_id='goal-1',
        created_at=created_at or _NOW,
    )


def _list_query(store: InMemoryNotificationRepository, policy: NotificationPolicy = _ENABLED) -> ListNotificationsQuery:
    """Запрос списка поверх тестового хранилища."""
    return ListNotificationsQuery(store=store, policy=policy)


def _count_query(
    store: InMemoryNotificationRepository, policy: NotificationPolicy = _ENABLED
) -> CountUnreadNotificationsQuery:
    """Запрос счётчика поверх тестового хранилища."""
    return CountUnreadNotificationsQuery(store=store, policy=policy)


def test_kind_defines_artifact_and_mismatch_is_rejected() -> None:
    """Вид уведомления закрепляет тип артефакта; произвольная пара недопустима."""
    # Arrange / Act
    valid = _notification('ntf_1')

    # Assert
    assert valid.artifact_type is NotificationArtifactType.GOAL
    with pytest.raises(ValueError, match='ведёт к'):
        replace(valid, artifact_type=cast('NotificationArtifactType', _OtherArtifact.DOCUMENT))


def test_notification_requires_identifiers() -> None:
    """Пустой идентификатор владельца или артефакта — ошибка, а не пустая запись."""
    with pytest.raises(ValueError, match='user_id'):
        replace(_notification('ntf_1'), user_id='  ')
    with pytest.raises(ValueError, match='artifact_id'):
        replace(_notification('ntf_1'), artifact_id='')


async def test_disabled_policy_writes_and_reads_nothing() -> None:
    """Выключенный флаг не оставляет записей и не отдаёт данных."""
    # Arrange
    store = InMemoryNotificationRepository()
    service = _service(store, policy=_DISABLED)

    # Act
    published = await service.publish(user_id='user-a', kind=NotificationKind.GOAL_READY, artifact_id='goal-1')
    page = await _list_query(store, _DISABLED).execute(user_id='user-a')
    unread = await _count_query(store, _DISABLED).execute(user_id='user-a')

    # Assert
    assert published is None
    assert page.items == ()
    assert unread == 0


async def test_publish_and_count_unread_are_owner_scoped() -> None:
    """Владелец видит свои записи и счётчик, другой пользователь — ноль."""
    # Arrange
    store = InMemoryNotificationRepository()
    service = _service(store)

    # Act
    await service.publish(user_id='user-a', kind=NotificationKind.GOAL_READY, artifact_id='goal-1')
    await service.publish(user_id='user-a', kind=NotificationKind.GOAL_READY, artifact_id='goal-2')
    page_a = await _list_query(store).execute(user_id='user-a')
    unread_a = await _count_query(store).execute(user_id='user-a')
    unread_b = await _count_query(store).execute(user_id='user-b')

    # Assert
    assert {item.kind for item in page_a.items} == {NotificationKind.GOAL_READY}
    assert unread_a == 2
    assert unread_b == 0


async def test_mark_read_is_idempotent_and_scoped() -> None:
    """Повтор не меняет время прочтения; чужой идентификатор не отмечается."""
    # Arrange
    store = InMemoryNotificationRepository()
    service = _service(store)
    published = await service.publish(user_id='user-a', kind=NotificationKind.GOAL_READY, artifact_id='goal-1')
    assert published is not None

    # Act
    first = await service.mark_read(user_id='user-a', notification_id=published.notification_id)
    second = await service.mark_read(user_id='user-a', notification_id=published.notification_id)
    foreign = await service.mark_read(user_id='user-b', notification_id=published.notification_id)
    unread = await _count_query(store).execute(user_id='user-a')

    # Assert
    assert first is True
    assert second is True
    assert foreign is False
    assert unread == 0


async def test_mark_all_read_touches_only_unread_of_owner() -> None:
    """Массовая отметка возвращает число изменённых записей владельца."""
    # Arrange
    store = InMemoryNotificationRepository()
    service = _service(store)
    await service.publish(user_id='user-a', kind=NotificationKind.GOAL_READY, artifact_id='goal-1')
    await service.publish(user_id='user-a', kind=NotificationKind.GOAL_READY, artifact_id='goal-2')
    await service.publish(user_id='user-b', kind=NotificationKind.GOAL_READY, artifact_id='goal-3')

    # Act
    changed = await service.mark_all_read(user_id='user-a')
    unread_b = await _count_query(store).execute(user_id='user-b')

    # Assert
    assert changed == 2
    assert unread_b == 1


async def test_list_returns_cursor_for_next_page() -> None:
    """Курсор продолжения отдаётся только когда записей больше страницы."""
    # Arrange
    store = InMemoryNotificationRepository()
    base = _NOW - timedelta(minutes=10)
    for index in range(3):
        await store.create(_notification(f'ntf_{index}', created_at=base + timedelta(minutes=index)))
    query = _list_query(store)

    # Act
    first = await query.execute(user_id='user-a', limit=2)
    second = await query.execute(user_id='user-a', limit=2, cursor=first.next_cursor)

    # Assert
    assert [item.notification_id for item in first.items] == ['ntf_2', 'ntf_1']
    assert first.next_cursor is not None
    assert [item.notification_id for item in second.items] == ['ntf_0']
    assert second.next_cursor is None


async def test_list_rejects_limit_out_of_range() -> None:
    """Слишком большая страница отклоняется, а не урезается молча."""
    store = InMemoryNotificationRepository()

    with pytest.raises(InvalidCommandError, match='диапазоне'):
        await _list_query(store).execute(user_id='user-a', limit=10_000)


async def test_publish_logs_event_without_artifact_text(caplog: pytest.LogCaptureFixture) -> None:
    """Создание уведомления пишется INFO без текста артефакта."""
    # Arrange
    store = InMemoryNotificationRepository()
    service = _service(store)

    # Act
    with caplog.at_level('INFO', logger='src.application.notifications.service'):
        await service.publish(user_id='user-a', kind=NotificationKind.GOAL_READY, artifact_id='goal-1')

    # Assert
    records = [record for record in caplog.records if record.getMessage() == 'уведомление создано']
    assert len(records) == 1
    assert records[0].levelname == 'INFO'
    assert records[0].__dict__['kind'] == 'goal.ready'
    assert 'goal-1' not in caplog.text


async def test_memory_updated_uses_revision_artifact_and_is_idempotent() -> None:
    """memory.updated привязан к ревизии, не содержит контента и не дублируется."""
    # Arrange
    store = InMemoryNotificationRepository()
    service = _service(store)

    # Act
    first = await service.publish(user_id='user-a', kind=NotificationKind.MEMORY_UPDATED, artifact_id='42')
    second = await service.publish(user_id='user-a', kind=NotificationKind.MEMORY_UPDATED, artifact_id='42')
    other_user = await service.publish(user_id='user-b', kind=NotificationKind.MEMORY_UPDATED, artifact_id='43')

    # Assert
    assert first is not None
    assert second is not None
    assert other_user is not None
    assert first.artifact_type is NotificationArtifactType.MEMORY_REVISION
    assert first.artifact_id == '42'
    assert first.notification_id == 'memory-revision-42'
    assert second.notification_id == first.notification_id
    page_a = await _list_query(store).execute(user_id='user-a')
    assert [item.notification_id for item in page_a.items] == ['memory-revision-42']
    page_b = await _list_query(store).execute(user_id='user-b')
    assert [item.notification_id for item in page_b.items] == ['memory-revision-43']


async def test_subagent_task_ready_publish_is_deterministic_and_owner_scoped() -> None:
    """Новый вид фоновой задачи получает детерминированный id и не виден чужому."""
    # Arrange
    store = InMemoryNotificationRepository()
    service = _service(store)

    # Act
    first = await service.publish(
        user_id='user-a',
        kind=NotificationKind.SUBAGENT_TASK_READY,
        artifact_id='task-1',
    )
    second = await service.publish(
        user_id='user-a',
        kind=NotificationKind.SUBAGENT_TASK_READY,
        artifact_id='task-1',
    )
    page_a = await _list_query(store).execute(user_id='user-a')
    page_b = await _list_query(store).execute(user_id='user-b')

    # Assert
    assert first is not None
    assert second is not None
    assert first.notification_id == second.notification_id == 'subagent-task-ready-task-1'
    assert first.kind is NotificationKind.SUBAGENT_TASK_READY
    assert first.artifact_type is NotificationArtifactType.SUBAGENT_TASK
    assert [item.artifact_id for item in page_a.items] == ['task-1']
    assert page_b.items == ()
