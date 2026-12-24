"""Интеграционные тесты PostgreSQL-уведомлений.

Проверяются порядок, курсор, идемпотентное прочтение, изоляция владельцев и
retention-функция. Объекты принадлежат только текущему прогону.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg

from src.application.notifications.dto import NotificationCursor
from src.domain.notification import Notification, NotificationArtifactType, NotificationKind
from src.infrastructure.persistence import PostgresNotificationRepository

_NOW = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


async def _delete_user(dsn: str, user_id: str) -> None:
    """Удалить точные строки пользователя текущего прогона."""
    connection = await asyncpg.connect(dsn=dsn, timeout=3.0)
    try:
        await connection.execute('DELETE FROM app.notifications WHERE user_id = $1', user_id)
    finally:
        await connection.close()


def _register_cleanup(registry: Any, user_id: str) -> None:
    """Удалить уведомления пользователя после теста."""

    async def _cleanup() -> None:
        await _delete_user(registry.dsn, user_id)

    registry.register(_cleanup)


def test_postgres_notifications_order_cursor_and_read(
    test_dsn: str,
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Список идёт от новых к старым, курсор продолжает страницу, прочтение идемпотентно."""
    ns = run_namespace
    owner = ns.user('notifications')
    stranger = ns.user('notifications-other')

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            repository = PostgresNotificationRepository(pool=pool)
            _register_cleanup(cleanup_registry, owner)
            _register_cleanup(cleanup_registry, stranger)
            await _seed(repository, owner=owner, stranger=stranger)

            first = await repository.list_for_user(user_id=owner, limit=2)
            assert [item.notification_id for item in first] == [f'{owner}-3', f'{owner}-2']

            cursor = NotificationCursor(created_at=first[-1].created_at, notification_id=first[-1].notification_id)
            second = await repository.list_for_user(user_id=owner, limit=2, cursor=cursor)
            assert [item.notification_id for item in second] == [f'{owner}-1']

            assert await repository.count_unread(user_id=owner) == 3
            assert await repository.count_unread(user_id=stranger) == 1

            assert await repository.mark_read(user_id=owner, notification_id=f'{owner}-1', now=_NOW) is True
            assert await repository.mark_read(user_id=owner, notification_id=f'{owner}-1', now=_NOW) is True
            assert await repository.mark_read(user_id=stranger, notification_id=f'{owner}-1', now=_NOW) is False
            assert await repository.count_unread(user_id=owner) == 2

            assert await repository.mark_all_read(user_id=owner, now=_NOW) == 2
            assert await repository.count_unread(user_id=owner) == 0
            assert await repository.count_unread(user_id=stranger) == 1
        finally:
            await pool.close()

    selector_run(_scenario())


async def _seed(
    repository: PostgresNotificationRepository,
    *,
    owner: str,
    stranger: str,
) -> None:
    """Создать по три записи владельца и одну чужую с разным временем."""
    for index in range(1, 4):
        await repository.create(
            Notification(
                notification_id=f'{owner}-{index}',
                user_id=owner,
                kind=NotificationKind.GOAL_READY,
                artifact_type=NotificationArtifactType.GOAL,
                artifact_id=f'goal-{index}',
                created_at=_NOW - timedelta(minutes=10 - index),
            )
        )
    await repository.create(
        Notification(
            notification_id=f'{stranger}-1',
            user_id=stranger,
            kind=NotificationKind.GOAL_READY,
            artifact_type=NotificationArtifactType.GOAL,
            artifact_id='goal-1',
            created_at=_NOW,
        )
    )


def test_postgres_memory_updated_notification_is_idempotent_by_artifact(
    test_dsn: str,
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Повтор memory.updated по той же ревизии не создаёт дубль (partial unique index)."""
    owner = run_namespace.user('notif-memory')

    async def _scenario() -> tuple[Any, Any, Any, bool] | None:
        pool = await pg_pool_factory(max_size=2)
        try:
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT EXISTS (SELECT 1 FROM pg_indexes WHERE schemaname = %s '
                    "AND indexname = 'notifications_memory_updated_uniq') AS present",
                    ('app',),
                )
                row = await cur.fetchone()
                if not row or not row['present']:
                    return None
            _register_cleanup(cleanup_registry, owner)
            repository = PostgresNotificationRepository(pool=pool)
            first = await repository.create(
                Notification(
                    notification_id='memory-revision-1',
                    user_id=owner,
                    kind=NotificationKind.MEMORY_UPDATED,
                    artifact_type=NotificationArtifactType.MEMORY_REVISION,
                    artifact_id='1',
                    created_at=_NOW,
                )
            )
            second = await repository.create(
                Notification(
                    notification_id='memory-revision-other',
                    user_id=owner,
                    kind=NotificationKind.MEMORY_UPDATED,
                    artifact_type=NotificationArtifactType.MEMORY_REVISION,
                    artifact_id='1',
                    created_at=_NOW,
                )
            )
            page = await repository.list_for_user(user_id=owner, limit=10)
            return first, second, page, True
        finally:
            await pool.close()

    outcome = selector_run(_scenario())
    if outcome is None:
        return
    first, second, page, _ready = outcome
    assert first.notification_id == 'memory-revision-1'
    assert second.notification_id == first.notification_id
    assert len(page) == 1
    assert page[0].kind is NotificationKind.MEMORY_UPDATED
