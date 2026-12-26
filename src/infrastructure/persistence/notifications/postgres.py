"""Уведомления в PostgreSQL: общий пул `psycopg`, схема `app` явно.

Список и счётчик читают только строки владельца; `mark_read` идемпотентен и не
перезаписывает уже проставленное время прочтения. Начисление и создание
уведомления не входят в транзакцию запуска: это отдельная запись транспорта.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.domain.notification import Notification, NotificationArtifactType, NotificationKind

if TYPE_CHECKING:
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

    from src.application.notifications.dto import NotificationCursor
    from src.infrastructure.persistence.pg_notify import PgNotifyPublisher

__all__ = ['PostgresNotificationRepository']

_COLUMNS = 'notification_id, user_id, kind, artifact_type, artifact_id, created_at, read_at'


class PostgresNotificationRepository:
    """Уведомления пользователей в PostgreSQL."""

    def __init__(
        self,
        *,
        pool: AsyncConnectionPool[Any],
        notify: PgNotifyPublisher | None = None,
    ) -> None:
        """Собрать репозиторий поверх общего пула `psycopg`."""
        self._pool = pool
        self._notify = notify

    async def create(self, notification: Notification) -> Notification:
        """Сохранить уведомление; повтор с тем же id/артефактом возвращает существующее."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f"""
                INSERT INTO app.notifications
                    (notification_id, user_id, kind, artifact_type, artifact_id, created_at, read_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                RETURNING {_COLUMNS}
                """,  # noqa: S608 - подставляется только константа списка колонок
                (
                    notification.notification_id,
                    notification.user_id,
                    notification.kind.value,
                    notification.artifact_type.value,
                    notification.artifact_id,
                    notification.created_at,
                    notification.read_at,
                ),
            )
            row = await cur.fetchone()
            if row is not None:
                # Сигнал уходит той же транзакцией: откат INSERT не разбудит UI.
                if self._notify is not None:
                    await self._notify.emit(
                        cur,
                        user_id=notification.user_id,
                        kind='notification.created',
                        entity_id=notification.notification_id,
                    )
                return _notification(row)
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.notifications WHERE notification_id = %s',  # noqa: S608 - константа колонок
                (notification.notification_id,),
            )
            row = await cur.fetchone()
            if row is None:
                await cur.execute(
                    f"""
                    SELECT {_COLUMNS}
                      FROM app.notifications
                     WHERE user_id = %s AND kind = %s AND artifact_type = %s AND artifact_id = %s
                     ORDER BY created_at ASC
                     LIMIT 1
                    """,  # noqa: S608 - подставляется только константа колонок
                    (
                        notification.user_id,
                        notification.kind.value,
                        notification.artifact_type.value,
                        notification.artifact_id,
                    ),
                )
                row = await cur.fetchone()
        if row is None:  # pragma: no cover - конфликт без строки невозможен при живом FK/идемпотентности
            return notification
        return _notification(row)

    async def list_for_user(
        self,
        *,
        user_id: str,
        limit: int,
        cursor: NotificationCursor | None = None,
    ) -> tuple[Notification, ...]:
        """Вернуть записи владельца от новых к старым после курсора."""
        params: list[Any] = [user_id]
        cursor_sql = ''
        if cursor is not None:
            cursor_sql = 'AND (created_at, notification_id) < (%s, %s)'
            params.extend([cursor.created_at, cursor.notification_id])
        params.append(limit)
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_COLUMNS}
                FROM app.notifications
                WHERE user_id = %s {cursor_sql}
                ORDER BY created_at DESC, notification_id DESC
                LIMIT %s
                """,  # noqa: S608 - подставляется только константа колонок и фрагмент курсора
                tuple(params),
            )
            rows = await cur.fetchall()
        return tuple(_notification(row) for row in rows)

    async def count_unread(self, *, user_id: str) -> int:
        """Вернуть число непрочитанных записей владельца."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                'SELECT COUNT(*) AS total FROM app.notifications WHERE user_id = %s AND read_at IS NULL',
                (user_id,),
            )
            row = await cur.fetchone()
        return int(row['total']) if row is not None else 0

    async def mark_read(self, *, user_id: str, notification_id: str, now: datetime) -> bool:
        """Отметить запись прочитанной; чужую запись не трогает."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.notifications
                SET read_at = COALESCE(read_at, %s)
                WHERE user_id = %s AND notification_id = %s
                RETURNING notification_id
                """,
                (now, user_id, notification_id),
            )
            row = await cur.fetchone()
        return row is not None

    async def mark_all_read(self, *, user_id: str, now: datetime) -> int:
        """Отметить все непрочитанные записи владельца и вернуть их число."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.notifications
                SET read_at = %s
                WHERE user_id = %s AND read_at IS NULL
                """,
                (now, user_id),
            )
            return int(cur.rowcount)


def _notification(row: Any) -> Notification:
    """Собрать доменное уведомление из строки."""
    return Notification(
        notification_id=str(row['notification_id']),
        user_id=str(row['user_id']),
        kind=NotificationKind(str(row['kind'])),
        artifact_type=NotificationArtifactType(str(row['artifact_type'])),
        artifact_id=str(row['artifact_id']),
        created_at=row['created_at'],
        read_at=row['read_at'],
    )
