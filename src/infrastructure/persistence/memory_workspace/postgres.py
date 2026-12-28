# ruff: noqa: S608 - весь SQL статический; подставляются только константы колонок.
"""PostgreSQL control plane файловой памяти: состояние, ревизии, inbox, задачи."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from src.application.errors import MemoryEpochChangedError, VersionConflictError
from src.application.memory_workspace.dto import (
    MemoryForgetResult,
    MemoryInboxItem,
    MemoryRevisionInfo,
    MemoryWorkspaceState,
)
from src.domain.memory_workspace import parse_manifest
from src.infrastructure.logging import get_logger
from src.infrastructure.persistence.memory_workspace.curation_postgres import (
    PostgresMemoryCurationJobRepository,
)

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresMemoryCurationJobRepository', 'PostgresMemoryWorkspaceRepository']

_log = get_logger(__name__)

_STATE_COLUMNS = (
    'user_id, active_revision, memory_epoch, read_paused, update_paused, '
    'last_curated_at, last_curated_run_created_at, last_curated_run_id, updated_at, last_curated_revision'
)
_REVISION_COLUMNS = 'revision_id, parent_revision, author, source_job_id, manifest, created_at'
_INBOX_COLUMNS = 'inbox_id, user_id, object_key, source_run_id, status, processed_at, processed_job_id, created_at'


def _to_state(row: dict[str, Any]) -> MemoryWorkspaceState:
    """Преобразовать строку `memory_workspace_state` в DTO."""
    return MemoryWorkspaceState(
        user_id=str(row['user_id']),
        active_revision=int(row['active_revision']) if row['active_revision'] is not None else None,
        memory_epoch=int(row['memory_epoch']),
        read_paused=bool(row['read_paused']),
        update_paused=bool(row['update_paused']),
        last_curated_at=row['last_curated_at'],
        last_curated_run_created_at=row['last_curated_run_created_at'],
        last_curated_run_id=row['last_curated_run_id'],
        updated_at=row['updated_at'],
        last_curated_revision=(
            int(row['last_curated_revision']) if row.get('last_curated_revision') is not None else None
        ),
    )


def _to_revision(row: dict[str, Any]) -> MemoryRevisionInfo:
    """Преобразовать строку ревизии в DTO с разобранным manifest."""
    source_job = row['source_job_id']
    return MemoryRevisionInfo(
        revision_id=int(row['revision_id']),
        parent_revision=int(row['parent_revision']) if row['parent_revision'] is not None else None,
        author=str(row['author']),
        source_job_id=UUID(str(source_job)) if source_job is not None else None,
        files=parse_manifest(row['manifest'] if isinstance(row['manifest'], dict) else {}),
        created_at=row['created_at'],
    )


def _to_inbox(row: dict[str, Any]) -> MemoryInboxItem:
    """Преобразовать строку inbox в DTO без текста."""
    job = row['processed_job_id']
    return MemoryInboxItem(
        inbox_id=UUID(str(row['inbox_id'])),
        user_id=str(row['user_id']),
        object_key=str(row['object_key']),
        source_run_id=row['source_run_id'],
        status=str(row['status']),
        created_at=row['created_at'],
        processed_at=row['processed_at'],
        processed_job_id=UUID(str(job)) if job is not None else None,
    )


class PostgresMemoryWorkspaceRepository:
    """Реализация портов control plane файловой памяти на psycopg."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Привязать репозиторий к общему пулу соединений."""
        self._pool = pool

    async def get_state(self, *, user_id: str) -> MemoryWorkspaceState | None:
        """Вернуть строку состояния или `None`."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_STATE_COLUMNS} FROM app.memory_workspace_state WHERE user_id = %s',
                (user_id,),
            )
            row = await cur.fetchone()
            return _to_state(row) if row is not None else None

    async def ensure_state(self, *, user_id: str, now: datetime) -> MemoryWorkspaceState:
        """Создать строку состояния при отсутствии без гонки."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                'INSERT INTO app.memory_workspace_state (user_id, updated_at) VALUES (%s, %s) '
                'ON CONFLICT (user_id) DO NOTHING',
                (user_id, now),
            )
            await cur.execute(
                f'SELECT {_STATE_COLUMNS} FROM app.memory_workspace_state WHERE user_id = %s',
                (user_id,),
            )
            row = await cur.fetchone()
            if row is None:
                raise RuntimeError('состояние файловой памяти не создано')
            return _to_state(row)

    async def allocate_revision_id(self) -> int:
        """Выделить `revision_id` из identity-последовательности без транзакции на I/O."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT nextval(pg_get_serial_sequence('app.memory_workspace_revisions', 'revision_id')) AS revision_id"
            )
            row = await cur.fetchone()
            if row is None:
                raise RuntimeError('не удалось выделить revision_id')
            return int(row['revision_id'])

    async def activate_revision(  # noqa: PLR0913 - параметры ревизии образуют единый CAS-контракт
        self,
        *,
        user_id: str,
        revision_id: int,
        parent_revision: int | None,
        author: str,
        source_job_id: UUID | None,
        manifest: dict[str, Any],
        expected_revision: int | None,
        expected_epoch: int,
        event_type: str,
        event_metadata: dict[str, Any],
        now: datetime,
    ) -> MemoryWorkspaceState:
        """CAS-активировать ревизию: epoch и активная ревизия проверяются под блокировкой."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                'INSERT INTO app.memory_workspace_state (user_id, updated_at) VALUES (%s, %s) '
                'ON CONFLICT (user_id) DO NOTHING',
                (user_id, now),
            )
            await cur.execute(
                'SELECT active_revision, memory_epoch FROM app.memory_workspace_state WHERE user_id = %s FOR UPDATE',
                (user_id,),
            )
            current = await cur.fetchone()
            if current is None:
                raise RuntimeError('состояние файловой памяти не найдено')
            actual_epoch = int(current['memory_epoch'])
            if actual_epoch != expected_epoch:
                _log.warning(
                    'ревизия памяти не активирована: поколение изменилось',
                    extra={
                        'user_id': user_id,
                        'revision_id': revision_id,
                        'expected_epoch': expected_epoch,
                        'actual_epoch': actual_epoch,
                    },
                )
                raise MemoryEpochChangedError('Поколение памяти изменилось; ревизия не активирована.')
            actual_revision = int(current['active_revision']) if current['active_revision'] is not None else None
            if actual_revision != expected_revision:
                _log.warning(
                    'ревизия памяти не активирована: конфликт активной ревизии',
                    extra={
                        'user_id': user_id,
                        'revision_id': revision_id,
                        'expected_revision': expected_revision,
                        'actual_revision': actual_revision,
                    },
                )
                raise VersionConflictError('Активная ревизия памяти изменилась.')
            if parent_revision != actual_revision:
                _log.warning(
                    'ревизия памяти не активирована: родитель не совпадает с активной',
                    extra={
                        'user_id': user_id,
                        'revision_id': revision_id,
                        'parent_revision': parent_revision,
                        'actual_revision': actual_revision,
                    },
                )
                raise VersionConflictError('Родительская ревизия памяти не совпадает с активной.')
            await cur.execute(
                """
                INSERT INTO app.memory_workspace_revisions
                    (revision_id, user_id, parent_revision, author, source_job_id, manifest, created_at)
                OVERRIDING SYSTEM VALUE
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    revision_id,
                    user_id,
                    parent_revision,
                    author,
                    source_job_id,
                    Jsonb(manifest),
                    now,
                ),
            )
            await cur.execute(
                f"""
                UPDATE app.memory_workspace_state
                   SET active_revision = %s, updated_at = %s
                 WHERE user_id = %s
                RETURNING {_STATE_COLUMNS}
                """,
                (revision_id, now, user_id),
            )
            state_row = await cur.fetchone()
            await cur.execute(
                """
                INSERT INTO app.memory_workspace_events
                    (event_id, user_id, revision_id, event_type, actor, metadata, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    uuid4(),
                    user_id,
                    revision_id,
                    event_type,
                    author,
                    Jsonb(event_metadata),
                    now,
                ),
            )
            if state_row is None:
                raise RuntimeError('состояние файловой памяти не обновлено')
            return _to_state(state_row)

    async def get_revision(self, *, user_id: str, revision_id: int) -> MemoryRevisionInfo | None:
        """Вернуть метаданные ревизии владельца."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_REVISION_COLUMNS} FROM app.memory_workspace_revisions '
                'WHERE user_id = %s AND revision_id = %s',
                (user_id, revision_id),
            )
            row = await cur.fetchone()
            return _to_revision(row) if row is not None else None

    async def list_revisions(self, *, user_id: str, limit: int) -> list[MemoryRevisionInfo]:
        """Вернуть ревизии владельца от новых к старым."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_REVISION_COLUMNS} FROM app.memory_workspace_revisions '
                'WHERE user_id = %s ORDER BY revision_id DESC LIMIT %s',
                (user_id, max(1, limit)),
            )
            return [_to_revision(row) for row in await cur.fetchall()]

    async def list_user_revisions_after(
        self,
        *,
        user_id: str,
        after_revision_id: int,
        limit: int,
    ) -> list[MemoryRevisionInfo]:
        """Вернуть пользовательские ревизии после указанной в порядке возрастания."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_REVISION_COLUMNS} FROM app.memory_workspace_revisions '
                "WHERE user_id = %s AND author = 'user' AND revision_id > %s "
                'ORDER BY revision_id ASC LIMIT %s',
                (user_id, max(0, after_revision_id), max(1, limit)),
            )
            return [_to_revision(row) for row in await cur.fetchall()]

    async def list_cleanup_candidates(
        self,
        *,
        user_id: str,
        keep_limit: int,
        older_than: datetime,
        active_revision: int | None,
    ) -> list[MemoryRevisionInfo]:
        """Вернуть старые ревизии вне последних `keep_limit`, кроме активной."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_REVISION_COLUMNS}
                  FROM app.memory_workspace_revisions
                 WHERE user_id = %s
                   AND revision_id IS DISTINCT FROM %s
                   AND (
                         created_at < %s
                         OR revision_id NOT IN (
                             SELECT revision_id
                               FROM app.memory_workspace_revisions
                              WHERE user_id = %s
                              ORDER BY revision_id DESC
                              LIMIT %s
                         )
                   )
                 ORDER BY revision_id ASC
                """,
                (user_id, active_revision, older_than, user_id, max(1, keep_limit)),
            )
            return [_to_revision(row) for row in await cur.fetchall()]

    async def delete_revision(self, *, user_id: str, revision_id: int) -> bool:
        """Удалить метаданные ревизии, защитив активную ревизию условием SQL."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                DELETE FROM app.memory_workspace_revisions
                 WHERE user_id = %s
                   AND revision_id = %s
                   AND revision_id IS DISTINCT FROM (
                       SELECT active_revision
                         FROM app.memory_workspace_state
                        WHERE user_id = %s
                   )
                RETURNING revision_id
                """,
                (user_id, revision_id, user_id),
            )
            return await cur.fetchone() is not None

    async def forget_all(self, *, user_id: str, actor: str, now: datetime) -> MemoryForgetResult:
        """Атомарно увеличить epoch, очистить ревизии/inbox и записать событие."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO app.memory_workspace_state
                    (user_id, active_revision, memory_epoch, last_curated_at, last_curated_run_created_at,
                     last_curated_run_id, updated_at, last_curated_revision)
                VALUES (%s, NULL, 1, %s, %s, '', %s, NULL)
                ON CONFLICT (user_id) DO UPDATE
                   SET memory_epoch = app.memory_workspace_state.memory_epoch + 1,
                       active_revision = NULL,
                       last_curated_at = EXCLUDED.last_curated_at,
                       last_curated_run_created_at = EXCLUDED.last_curated_run_created_at,
                       last_curated_run_id = EXCLUDED.last_curated_run_id,
                       last_curated_revision = NULL,
                       updated_at = EXCLUDED.updated_at
                RETURNING memory_epoch
                """,
                (user_id, now, now, now),
            )
            epoch_row = await cur.fetchone()
            if epoch_row is None:
                raise RuntimeError('поколение памяти не обновлено')
            epoch = int(epoch_row['memory_epoch'])
            await cur.execute(
                'UPDATE app.memory_workspace_revisions SET parent_revision = NULL '
                'WHERE user_id = %s AND parent_revision IS NOT NULL',
                (user_id,),
            )
            await cur.execute('DELETE FROM app.memory_workspace_revisions WHERE user_id = %s', (user_id,))
            revisions_removed = max(0, cur.rowcount)
            await cur.execute('DELETE FROM app.memory_inbox WHERE user_id = %s', (user_id,))
            inbox_removed = max(0, cur.rowcount)
            await cur.execute(
                """
                UPDATE app.memory_curation_jobs
                   SET status = 'discarded', error_code = 'forget_all', lease_until = NULL,
                       updated_at = %s, finished_at = %s
                 WHERE user_id = %s AND status IN ('pending', 'running')
                """,
                (now, now, user_id),
            )
            await cur.execute(
                """
                INSERT INTO app.memory_workspace_events
                    (event_id, user_id, revision_id, event_type, actor, metadata, created_at)
                VALUES (%s, %s, NULL, 'forget.completed', %s, %s, %s)
                """,
                (
                    uuid4(),
                    user_id,
                    actor,
                    Jsonb(
                        {
                            'memory_epoch': epoch,
                            'revisions_removed': revisions_removed,
                            'inbox_removed': inbox_removed,
                        }
                    ),
                    now,
                ),
            )
            return MemoryForgetResult(
                memory_epoch=epoch,
                revisions_removed=revisions_removed,
                inbox_removed=inbox_removed,
                content_cleaned=False,
            )

    async def set_controls(
        self,
        *,
        user_id: str,
        read_paused: bool | None,
        update_paused: bool | None,
        actor: str,
        now: datetime,
    ) -> MemoryWorkspaceState:
        """Сохранить переключатели и записать событие `controls.updated`."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                'INSERT INTO app.memory_workspace_state (user_id, updated_at) VALUES (%s, %s) '
                'ON CONFLICT (user_id) DO NOTHING',
                (user_id, now),
            )
            if read_paused is None and update_paused is None:
                await cur.execute(
                    f'SELECT {_STATE_COLUMNS} FROM app.memory_workspace_state WHERE user_id = %s',
                    (user_id,),
                )
                row = await cur.fetchone()
                if row is None:
                    raise RuntimeError('состояние файловой памяти не найдено')
                return _to_state(row)
            await cur.execute(
                f"""
                UPDATE app.memory_workspace_state
                   SET read_paused = COALESCE(%s::boolean, read_paused),
                       update_paused = COALESCE(%s::boolean, update_paused),
                       updated_at = %s
                 WHERE user_id = %s
                RETURNING {_STATE_COLUMNS}
                """,
                (read_paused, update_paused, now, user_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise RuntimeError('состояние файловой памяти не найдено')
            state = _to_state(row)
            await cur.execute(
                """
                INSERT INTO app.memory_workspace_events
                    (event_id, user_id, revision_id, event_type, actor, metadata, created_at)
                VALUES (%s, %s, NULL, 'controls.updated', %s, %s, %s)
                """,
                (
                    uuid4(),
                    user_id,
                    actor,
                    Jsonb({'read_paused': state.read_paused, 'update_paused': state.update_paused}),
                    now,
                ),
            )
            return state

    async def create_inbox_item(
        self,
        *,
        inbox_id: UUID,
        user_id: str,
        object_key: str,
        source_run_id: str | None,
        max_items: int,
        now: datetime,
    ) -> MemoryInboxItem | None:
        """Создать pending-заметку под per-user блокировкой лимита."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                'INSERT INTO app.memory_workspace_state (user_id, updated_at) VALUES (%s, %s) '
                'ON CONFLICT (user_id) DO NOTHING',
                (user_id, now),
            )
            await cur.execute('SELECT 1 FROM app.memory_workspace_state WHERE user_id = %s FOR UPDATE', (user_id,))
            await cur.execute(
                "SELECT count(*) AS n FROM app.memory_inbox WHERE user_id = %s AND status = 'pending'",
                (user_id,),
            )
            count_row = await cur.fetchone()
            pending_count = int(count_row['n']) if count_row is not None else 0
            if pending_count >= max_items:
                return None
            await cur.execute(
                f"""
                INSERT INTO app.memory_inbox
                    (inbox_id, user_id, object_key, source_run_id, status, created_at)
                VALUES (%s, %s, %s, %s, 'pending', %s)
                RETURNING {_INBOX_COLUMNS}
                """,
                (inbox_id, user_id, object_key, source_run_id, now),
            )
            row = await cur.fetchone()
            if row is None:
                raise RuntimeError('заметка inbox не создана')
            await cur.execute(
                """
                INSERT INTO app.memory_workspace_events
                    (event_id, user_id, revision_id, event_type, actor, metadata, created_at)
                VALUES (%s, %s, NULL, 'inbox.created', 'system', %s, %s)
                """,
                (
                    uuid4(),
                    user_id,
                    Jsonb({'inbox_id': str(inbox_id), 'source_run_id': source_run_id}),
                    now,
                ),
            )
            return _to_inbox(row)

    async def list_inbox_items(
        self,
        *,
        user_id: str,
        status: str | None,
        limit: int,
    ) -> list[MemoryInboxItem]:
        """Вернуть метаданные заметок владельца по статусу."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            if status is None:
                await cur.execute(
                    f'SELECT {_INBOX_COLUMNS} FROM app.memory_inbox '
                    'WHERE user_id = %s ORDER BY created_at ASC, inbox_id ASC LIMIT %s',
                    (user_id, max(1, limit)),
                )
            else:
                await cur.execute(
                    f'SELECT {_INBOX_COLUMNS} FROM app.memory_inbox '
                    'WHERE user_id = %s AND status = %s '
                    'ORDER BY created_at ASC, inbox_id ASC LIMIT %s',
                    (user_id, status, max(1, limit)),
                )
            return [_to_inbox(row) for row in await cur.fetchall()]

    async def count_pending_for_user(self, *, user_id: str) -> int:
        """Посчитать pending-заметки владельца без чтения текста из S3."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                "SELECT count(*) AS n FROM app.memory_inbox WHERE user_id = %s AND status = 'pending'",
                (user_id,),
            )
            row = await cur.fetchone()
            return int(row['n']) if row is not None else 0

    async def get_inbox_item(self, *, user_id: str, inbox_id: UUID) -> MemoryInboxItem | None:
        """Вернуть заметку владельца или `None`."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_INBOX_COLUMNS} FROM app.memory_inbox WHERE user_id = %s AND inbox_id = %s',
                (user_id, inbox_id),
            )
            row = await cur.fetchone()
            return _to_inbox(row) if row is not None else None

    async def discard_inbox_item(
        self,
        *,
        user_id: str,
        inbox_id: UUID,
        actor: str,
        now: datetime,
    ) -> MemoryInboxItem | None:
        """Перевести pending-заметку владельца в `discarded` (идемпотентно)."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_INBOX_COLUMNS} FROM app.memory_inbox WHERE user_id = %s AND inbox_id = %s FOR UPDATE',
                (user_id, inbox_id),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            item = _to_inbox(row)
            if item.status != 'pending':
                return item
            await cur.execute(
                f"""
                UPDATE app.memory_inbox
                   SET status = 'discarded', processed_at = %s
                 WHERE user_id = %s AND inbox_id = %s
                RETURNING {_INBOX_COLUMNS}
                """,
                (now, user_id, inbox_id),
            )
            updated = await cur.fetchone()
            await cur.execute(
                """
                INSERT INTO app.memory_workspace_events
                    (event_id, user_id, revision_id, event_type, actor, metadata, created_at)
                VALUES (%s, %s, NULL, 'inbox.discarded', %s, %s, %s)
                """,
                (
                    uuid4(),
                    user_id,
                    actor,
                    Jsonb({'inbox_id': str(inbox_id)}),
                    now,
                ),
            )
            return _to_inbox(updated) if updated is not None else item

    async def mark_inbox_processed(
        self,
        *,
        user_id: str,
        inbox_ids: Sequence[UUID],
        job_id: UUID | None,
        actor: str,
        now: datetime,
    ) -> int:
        """Перевести pending-заметки владельца в `processed` без удаления текста."""
        if not inbox_ids:
            return 0
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.memory_inbox
                   SET status = 'processed', processed_at = %s, processed_job_id = %s
                 WHERE user_id = %s AND inbox_id = ANY(%s::uuid[]) AND status = 'pending'
                RETURNING inbox_id
                """,
                (now, job_id, user_id, list(inbox_ids)),
            )
            rows = await cur.fetchall()
            updated = len(rows)
            if updated:
                await cur.execute(
                    """
                    INSERT INTO app.memory_workspace_events
                        (event_id, user_id, revision_id, event_type, actor, metadata, created_at)
                    VALUES (%s, %s, NULL, 'inbox.processed', %s, %s, %s)
                    """,
                    (
                        uuid4(),
                        user_id,
                        actor,
                        Jsonb({'count': updated, 'job_id': str(job_id) if job_id is not None else None}),
                        now,
                    ),
                )
            return updated

    async def delete_all_inbox(self, *, user_id: str) -> int:
        """Удалить метаданные inbox пользователя."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute('DELETE FROM app.memory_inbox WHERE user_id = %s', (user_id,))
            return max(0, cur.rowcount)

    async def has_pending_since(self, *, user_id: str, since: datetime | None) -> bool:
        """Проверить pending-заметку новее `since` без чтения текста из S3."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                SELECT EXISTS (
                    SELECT 1
                      FROM app.memory_inbox
                     WHERE user_id = %s
                       AND status = 'pending'
                       AND (%s::timestamptz IS NULL OR created_at > %s)
                ) AS present
                """,
                (user_id, since, since),
            )
            row = await cur.fetchone()
            return bool(row and row['present'])
