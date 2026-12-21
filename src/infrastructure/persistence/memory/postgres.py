# ruff: noqa: S608 - весь SQL статический; подставляется только константа колонок.
"""PostgreSQL-реализация памяти (`app.memories`, `app.memory_*`)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID, uuid4

from psycopg.types.json import Jsonb

from src.application.errors import MemoryEpochChangedError, NotFoundError, VersionConflictError
from src.application.memory.dto import MemoryUserState
from src.domain.memory import (
    AssertionMode,
    ConfirmationState,
    MemoryKind,
    MemoryOrigin,
    MemoryRecord,
    MemoryStatus,
    ScopeType,
)
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from datetime import datetime
    from typing import LiteralString

    from psycopg import AsyncConnection
    from psycopg_pool import AsyncConnectionPool

    from src.application.memory.dto import TimeIntent

__all__ = ['PostgresMemoryRepository']

_log = get_logger(__name__)

_COLUMNS = (
    'memory_id, logical_id, revision, user_id, kind, slot_key, value, content, scope_type, scope_id, '
    'origin_type, assertion_mode, confirmation_state, status, source_refs, supersedes_id, is_pinned, '
    'observed_at, valid_from, valid_to, review_after, expires_at, run_id, source_segment_id, '
    'extractor_version, schema_version, policy_version, memory_epoch, created_at, deleted_at'
)


def _escape_like(value: str) -> str:
    """Экранировать `%` и `_`, чтобы поиск не превращался в wildcard-запрос."""
    return value.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')


def _to_record(row: dict[str, Any]) -> MemoryRecord:
    """Преобразовать строку `app.memories` в доменную запись."""
    return MemoryRecord(
        memory_id=UUID(str(row['memory_id'])),
        logical_id=UUID(str(row['logical_id'])),
        revision=int(row['revision']),
        user_id=str(row['user_id']),
        kind=MemoryKind(str(row['kind'])),
        slot_key=row['slot_key'],
        value=row['value'],
        content=str(row['content']),
        scope_type=ScopeType(str(row['scope_type'])),
        scope_id=row['scope_id'],
        origin_type=MemoryOrigin(str(row['origin_type'])),
        assertion_mode=AssertionMode(str(row['assertion_mode'])),
        confirmation_state=ConfirmationState(str(row['confirmation_state'])),
        status=MemoryStatus(str(row['status'])),
        source_refs=tuple(row['source_refs'] or ()),
        supersedes_id=UUID(str(row['supersedes_id'])) if row['supersedes_id'] else None,
        is_pinned=bool(row['is_pinned']),
        observed_at=row['observed_at'],
        valid_from=row['valid_from'],
        valid_to=row['valid_to'],
        review_after=row['review_after'],
        expires_at=row['expires_at'],
        run_id=row['run_id'],
        source_segment_id=row['source_segment_id'],
        extractor_version=row['extractor_version'],
        schema_version=int(row['schema_version']),
        policy_version=str(row['policy_version']),
        memory_epoch=int(row['memory_epoch']),
        created_at=row['created_at'],
        deleted_at=row['deleted_at'],
    )


class PostgresMemoryRepository:
    """Память в PostgreSQL: все замещения — в одной транзакции."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Привязать репозиторий к общему пулу."""
        self._pool = pool

    @asynccontextmanager
    async def _connection(self) -> AsyncGenerator[AsyncConnection[Any]]:
        """Открыть соединение пула (или использовать внешнюю транзакцию)."""
        async with self._pool.connection() as conn:
            yield conn

    async def propose(self, record: MemoryRecord, *, expected_epoch: int | None = None) -> MemoryRecord:
        """Сохранить запись с идемпотентностью по source segment.

        При `expected_epoch` строка состояния блокируется до INSERT: Forget All,
        уже увеличивший поколение, выигрывает, и запись не создаётся.
        """
        async with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            if expected_epoch is not None:
                await cur.execute(
                    'INSERT INTO app.memory_user_state (user_id) VALUES (%s) ON CONFLICT (user_id) DO NOTHING',
                    (record.user_id,),
                )
                await cur.execute(
                    'SELECT memory_epoch FROM app.memory_user_state WHERE user_id = %s FOR UPDATE',
                    (record.user_id,),
                )
                state_row = await cur.fetchone()
                current_epoch = int(state_row['memory_epoch']) if state_row is not None else 0
                if current_epoch != expected_epoch:
                    _log.warning(
                        'запись памяти отброшена: поколение изменилось',
                        extra={
                            'user_id': record.user_id,
                            'memory_id': str(record.memory_id),
                            'expected_epoch': expected_epoch,
                            'current_epoch': current_epoch,
                        },
                    )
                    raise MemoryEpochChangedError('Поколение памяти изменилось; запись отброшена.')
            await cur.execute(
                f"""
                INSERT INTO app.memories ({_COLUMNS})
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                RETURNING {_COLUMNS}
                """,
                _insert_values(record),
            )
            row = await cur.fetchone()
            if row is not None:
                await self._bump(conn, record.user_id)
                return _to_record(row)
            if record.source_segment_id:
                await cur.execute(
                    f"""
                    SELECT {_COLUMNS} FROM app.memories
                     WHERE user_id = %s AND source_segment_id = %s
                       AND extractor_version IS NOT DISTINCT FROM %s
                       AND COALESCE(slot_key, '') = COALESCE(%s, '')
                       AND deleted_at IS NULL
                     LIMIT 1
                    """,
                    (
                        record.user_id,
                        record.source_segment_id,
                        record.extractor_version,
                        record.slot_key,
                    ),
                )
                existing = await cur.fetchone()
                if existing is not None:
                    _log.debug(
                        'дубликат сегмента памяти, возвращена существующая запись',
                        extra={'user_id': record.user_id, 'memory_id': str(existing['memory_id'])},
                    )
                    return _to_record(existing)
            raise VersionConflictError('Запись памяти уже существует.')

    async def get(self, *, user_id: str, memory_id: UUID) -> MemoryRecord | None:
        """Вернуть запись владельца."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.memories WHERE memory_id = %s AND user_id = %s AND deleted_at IS NULL',
                (memory_id, user_id),
            )
            row = await cur.fetchone()
            return _to_record(row) if row is not None else None

    async def current_for_slot(
        self,
        *,
        user_id: str,
        slot_key: str,
        scope_type: ScopeType,
        scope_id: str | None,
        now: datetime,
    ) -> MemoryRecord | None:
        """Текущее active-значение слота."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_COLUMNS} FROM app.memories
                 WHERE user_id = %s AND slot_key = %s AND scope_type = %s
                   AND COALESCE(scope_id, '') = COALESCE(%s, '')
                   AND status = 'active' AND deleted_at IS NULL
                   AND (valid_to IS NULL OR valid_to > %s)
                 LIMIT 1
                """,
                (user_id, slot_key, scope_type.value, scope_id, now),
            )
            row = await cur.fetchone()
            return _to_record(row) if row is not None else None

    async def list_records(
        self,
        *,
        user_id: str,
        include_history: bool,
        scope_type: ScopeType | None = None,
        scope_id: str | None = None,
        limit: int | None = None,
    ) -> list[MemoryRecord]:
        """Список записей пользователя."""
        clauses = ['user_id = %s', 'deleted_at IS NULL']
        params: list[Any] = [user_id]
        if not include_history:
            clauses.append("status IN ('active', 'candidate')")
        if scope_type is not None:
            clauses.append('scope_type = %s')
            params.append(scope_type.value)
        if scope_id is not None:
            clauses.append('scope_id = %s')
            params.append(scope_id)
        sql = f'SELECT {_COLUMNS} FROM app.memories WHERE {" AND ".join(clauses)} ORDER BY created_at DESC'
        if limit is not None:
            sql += ' LIMIT %s'
            params.append(limit)
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(cast('LiteralString', sql), params)
            return [_to_record(row) for row in await cur.fetchall()]

    async def list_context_records(
        self,
        *,
        user_id: str,
        scope_type: ScopeType | None,
        scope_id: str | None,
        now: datetime,
        limit: int,
    ) -> list[MemoryRecord]:
        """Ограниченная выборка записей pinned-проекции (фильтры в SQL)."""
        include_scoped = scope_type is not None and scope_type is not ScopeType.GLOBAL
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f"""
                SELECT {_COLUMNS} FROM app.memories
                 WHERE user_id = %s
                   AND deleted_at IS NULL
                   AND status = 'active'
                   AND confirmation_state = 'confirmed'
                   AND (
                         (kind = 'semantic' AND is_pinned
                          AND (valid_from IS NULL OR valid_from <= %s)
                          AND (valid_to IS NULL OR valid_to > %s))
                         OR
                         (kind = 'procedural' AND (valid_to IS NULL OR valid_to > %s))
                       )
                   AND (
                         scope_type = 'global'
                         OR (%s::boolean AND scope_type = %s
                             AND COALESCE(scope_id, '') = COALESCE(%s, ''))
                       )
                 ORDER BY CASE WHEN kind = 'semantic' THEN 0 ELSE 1 END, created_at DESC
                 LIMIT %s
                """,
                (
                    user_id,
                    now,
                    now,
                    now,
                    include_scoped,
                    scope_type.value if scope_type is not None else None,
                    scope_id,
                    max(1, limit),
                ),
            )
            return [_to_record(row) for row in await cur.fetchall()]

    async def search(
        self,
        *,
        user_id: str,
        query: str,
        time_intent: TimeIntent,
        limit: int,
        now: datetime,
    ) -> list[MemoryRecord]:
        """Поиск: FTS/ILIKE по content + exact slot; current/historical."""
        needle = f'%{_escape_like(query.strip())}%'
        params: list[Any]
        if time_intent == 'current':
            clauses = [
                'user_id = %s',
                'deleted_at IS NULL',
                "status = 'active'",
                "(kind NOT IN ('semantic', 'procedural') OR confirmation_state = 'confirmed')",
                '(expires_at IS NULL OR expires_at > %s)',
            ]
            params = [user_id, now]
        else:
            clauses = [
                'user_id = %s',
                'deleted_at IS NULL',
                "status IN ('active', 'superseded', 'expired', 'revoked')",
            ]
            params = [user_id]
        if query.strip():
            clauses.append(
                "(content ILIKE %s ESCAPE '\\' OR slot_key ILIKE %s ESCAPE '\\' "
                "OR to_tsvector('simple', content) @@ plainto_tsquery('simple', %s))"
            )
            params.extend([needle, needle, query])
        params.append(limit)
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                cast(
                    'LiteralString',
                    f'SELECT {_COLUMNS} FROM app.memories WHERE {" AND ".join(clauses)} ORDER BY observed_at DESC LIMIT %s',
                ),
                params,
            )
            return [_to_record(row) for row in await cur.fetchall()]

    async def activate(
        self,
        *,
        user_id: str,
        memory_id: UUID,
        expected_revision: int | None,
        now: datetime,
    ) -> MemoryRecord:
        """Подтвердить кандидата и вытеснить active того же слота в одной транзакции."""
        async with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            candidate = await self._lock_record(cur, user_id=user_id, memory_id=memory_id)
            if candidate.status is not MemoryStatus.CANDIDATE:
                _log.warning(
                    'кандидат памяти уже обработан',
                    extra={'user_id': user_id, 'memory_id': str(memory_id), 'status': candidate.status.value},
                )
                raise VersionConflictError('Кандидат уже обработан.', details={'memory_id': str(memory_id)})
            if expected_revision is not None and candidate.revision != expected_revision:
                _log.warning(
                    'конфликт ревизии кандидата памяти',
                    extra={
                        'user_id': user_id,
                        'memory_id': str(memory_id),
                        'expected_revision': expected_revision,
                        'actual_revision': candidate.revision,
                    },
                )
                raise VersionConflictError('Ревизия кандидата изменилась.')
            current: MemoryRecord | None = None
            if candidate.slot_key:
                await cur.execute(
                    f"""
                    SELECT {_COLUMNS} FROM app.memories
                     WHERE user_id = %s AND slot_key = %s AND scope_type = %s
                       AND COALESCE(scope_id, '') = COALESCE(%s, '')
                       AND status = 'active' AND deleted_at IS NULL
                     FOR UPDATE
                    """,
                    (user_id, candidate.slot_key, candidate.scope_type.value, candidate.scope_id),
                )
                row = await cur.fetchone()
                current = _to_record(row) if row is not None else None
            if current is not None:
                await cur.execute(
                    "UPDATE app.memories SET status = 'superseded', is_pinned = FALSE WHERE memory_id = %s",
                    (current.memory_id,),
                )
            await cur.execute(
                f"""
                UPDATE app.memories
                   SET status = 'active', confirmation_state = 'confirmed', supersedes_id = %s,
                       valid_from = %s, expires_at = NULL
                 WHERE memory_id = %s
                RETURNING {_COLUMNS}
                """,
                (current.memory_id if current else candidate.supersedes_id, now, memory_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise NotFoundError('Запись памяти не найдена.')
            await self._bump(conn, user_id)
            return _to_record(row)

    async def revise(
        self,
        *,
        user_id: str,
        memory_id: UUID,
        expected_revision: int,
        value: Any,
        content: str,
        now: datetime,
    ) -> MemoryRecord:
        """Создать новую ревизию и вытеснить старую в одной транзакции."""
        async with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            existing = await self._lock_record(cur, user_id=user_id, memory_id=memory_id)
            if existing.revision != expected_revision:
                _log.warning(
                    'конфликт ревизии записи памяти',
                    extra={
                        'user_id': user_id,
                        'memory_id': str(memory_id),
                        'expected_revision': expected_revision,
                        'actual_revision': existing.revision,
                    },
                )
                raise VersionConflictError('Ревизия записи изменилась.')
            new_id = uuid4()
            # Сначала освобождаем unique-index active-слота, затем вставляем новую активную ревизию.
            await cur.execute(
                "UPDATE app.memories SET status = 'superseded', is_pinned = FALSE WHERE memory_id = %s",
                (memory_id,),
            )
            await cur.execute(
                f"""
                INSERT INTO app.memories ({_COLUMNS})
                SELECT %s, logical_id, revision + 1, user_id, kind, slot_key, %s, %s, scope_type, scope_id,
                       'user_ui', 'explicit', 'confirmed', 'active', source_refs, %s, %s,
                       %s, %s, NULL, review_after, expires_at, run_id, NULL, extractor_version,
                       schema_version, policy_version, memory_epoch, %s, NULL
                  FROM app.memories WHERE memory_id = %s
                RETURNING {_COLUMNS}
                """,
                (
                    new_id,
                    Jsonb(value) if value is not None else None,
                    content,
                    existing.memory_id,
                    existing.is_pinned,
                    now,
                    now,
                    now,
                    memory_id,
                ),
            )
            row = await cur.fetchone()
            if row is None:
                raise NotFoundError('Запись памяти не найдена.')
            await self._bump(conn, user_id)
            return _to_record(row)

    async def set_pinned(self, *, user_id: str, memory_id: UUID, pinned: bool, now: datetime) -> MemoryRecord:
        """Закрепить/открепить запись (изменение и revision — одной транзакцией)."""
        del now
        async with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.memories SET is_pinned = %s
                 WHERE memory_id = %s AND user_id = %s AND deleted_at IS NULL
                   AND kind = 'semantic' AND status = 'active' AND confirmation_state = 'confirmed'
                RETURNING {_COLUMNS}
                """,
                (pinned, memory_id, user_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise VersionConflictError('Закрепить можно только confirmed active semantic.')
            await self._bump(conn, user_id)
            return _to_record(row)

    async def reject(self, *, user_id: str, memory_id: UUID, now: datetime) -> MemoryRecord:
        """Отклонить кандидата (изменение и revision — одной транзакцией)."""
        del now
        async with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                f"""
                UPDATE app.memories SET status = 'rejected'
                 WHERE memory_id = %s AND user_id = %s AND status = 'candidate' AND deleted_at IS NULL
                RETURNING {_COLUMNS}
                """,
                (memory_id, user_id),
            )
            row = await cur.fetchone()
            if row is None:
                raise VersionConflictError('Отклонить можно только кандидата.')
            await self._bump(conn, user_id)
            return _to_record(row)

    async def delete(self, *, user_id: str, memory_id: UUID, now: datetime) -> None:
        """Мягко удалить и затереть content/value (удаление и ревизия — атомарно)."""
        async with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.memories
                   SET status = 'revoked', content = '[deleted]', value = NULL,
                       is_pinned = FALSE, deleted_at = %s
                 WHERE memory_id = %s AND user_id = %s AND deleted_at IS NULL
                """,
                (now, memory_id, user_id),
            )
            if cur.rowcount == 0:
                raise NotFoundError('Запись памяти не найдена.')
            await self._bump(conn, user_id)

    async def forget_all(self, *, user_id: str, now: datetime) -> None:
        """Удалить все записи и увеличить эпоху (одна транзакция)."""
        async with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.memories
                   SET status = 'revoked', content = '[deleted]', value = NULL,
                       is_pinned = FALSE, deleted_at = %s
                 WHERE user_id = %s AND deleted_at IS NULL
                """,
                (now, user_id),
            )
            # `rowcount` следующего UPSERT всегда 1: захватываем счётчик удалённых записей сразу.
            deleted = cur.rowcount
            await cur.execute(
                """
                INSERT INTO app.memory_user_state
                    (user_id, memory_revision, memory_epoch, epoch_updated_at, updated_at)
                VALUES (%s, 1, 1, %s, %s)
                ON CONFLICT (user_id) DO UPDATE
                   SET memory_revision = app.memory_user_state.memory_revision + 1,
                       memory_epoch = app.memory_user_state.memory_epoch + 1,
                       epoch_updated_at = EXCLUDED.updated_at,
                       updated_at = EXCLUDED.updated_at
                RETURNING memory_epoch
                """,
                (user_id, now, now),
            )
            epoch_row = await cur.fetchone()
        _log.info(
            'память пользователя очищена',
            extra={
                'user_id': user_id,
                'deleted_count': deleted,
                'memory_epoch': int(epoch_row['memory_epoch']) if epoch_row is not None else None,
            },
        )

    async def state(self, *, user_id: str) -> MemoryUserState:
        """Вернуть ревизию/эпоху; если строки ещё нет — значения по умолчанию без записи."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                'SELECT memory_revision, memory_epoch, epoch_updated_at, read_paused, write_paused '
                'FROM app.memory_user_state WHERE user_id = %s',
                (user_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return MemoryUserState()
            return MemoryUserState(
                memory_revision=int(row['memory_revision']),
                memory_epoch=int(row['memory_epoch']),
                epoch_updated_at=row['epoch_updated_at'],
                read_paused=bool(row['read_paused']),
                write_paused=bool(row['write_paused']),
            )

    async def set_controls(
        self,
        *,
        user_id: str,
        read_paused: bool,
        write_paused: bool,
        now: datetime,
    ) -> MemoryUserState:
        """Сохранить переключатели «не использовать/не записывать»."""
        async with self._connection() as conn, conn.cursor() as cur:
            # Один statement с RETURNING: revision и переключатели не расходятся
            # между автокоммит-операциями.
            await cur.execute(
                """
                INSERT INTO app.memory_user_state
                    (user_id, memory_revision, memory_epoch, epoch_updated_at, read_paused, write_paused, updated_at)
                VALUES (%s, 1, 0, NULL, %s, %s, %s)
                ON CONFLICT (user_id) DO UPDATE
                   SET read_paused = EXCLUDED.read_paused,
                       write_paused = EXCLUDED.write_paused,
                       memory_revision = app.memory_user_state.memory_revision + 1,
                       updated_at = EXCLUDED.updated_at
                RETURNING memory_revision, memory_epoch, epoch_updated_at, read_paused, write_paused
                """,
                (user_id, read_paused, write_paused, now),
            )
            stored = await cur.fetchone()
        if stored is None:
            return MemoryUserState(read_paused=read_paused, write_paused=write_paused)
        return MemoryUserState(
            memory_revision=int(stored['memory_revision']),
            memory_epoch=int(stored['memory_epoch']),
            epoch_updated_at=stored['epoch_updated_at'],
            read_paused=bool(stored['read_paused']),
            write_paused=bool(stored['write_paused']),
        )

    async def expire(self, *, now: datetime) -> int:
        """Пометить истёкшие кандидаты/эпизоды как expired (атомарно с revision)."""
        async with self._connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.memories
                   SET status = 'expired', is_pinned = FALSE
                 WHERE deleted_at IS NULL AND expires_at IS NOT NULL AND expires_at <= %s
                   AND status IN ('candidate', 'active')
                RETURNING user_id
                """,
                (now,),
            )
            rows = await cur.fetchall()
            user_ids = {str(row['user_id']) for row in rows}
            for user_id in user_ids:
                await self._bump(conn, user_id)
            return len(rows)

    async def record_event(
        self,
        *,
        user_id: str,
        memory_id: UUID | None,
        event_type: str,
        revision: int | None,
        memory_epoch: int,
        actor: str,
        metadata: dict[str, Any] | None = None,
        now: datetime,
    ) -> None:
        """Записать аудит без content."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO app.memory_events
                    (event_id, user_id, memory_id, event_type, revision, memory_epoch, actor, metadata, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (uuid4(), user_id, memory_id, event_type, revision, memory_epoch, actor, Jsonb(metadata or {}), now),
            )

    async def record_projection_event(
        self,
        *,
        user_id: str,
        revision: int,
        memory_epoch: int,
        metadata: dict[str, Any],
        now: datetime,
    ) -> bool:
        """Записать `memory.projection.built` один раз на ревизию (атомарно в SQL)."""
        async with self._connection() as conn, conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO app.memory_events
                    (event_id, user_id, memory_id, event_type, revision, memory_epoch, actor, metadata, created_at)
                SELECT %s, %s, NULL, 'memory.projection.built', %s, %s, 'system', %s, %s
                 WHERE NOT EXISTS (
                       SELECT 1 FROM app.memory_events
                        WHERE user_id = %s
                          AND event_type = 'memory.projection.built'
                          AND revision = %s
                          AND memory_epoch = %s
                 )
                RETURNING event_id
                """,
                (
                    uuid4(),
                    user_id,
                    revision,
                    memory_epoch,
                    Jsonb(metadata),
                    now,
                    user_id,
                    revision,
                    memory_epoch,
                ),
            )
            return await cur.fetchone() is not None

    async def _lock_record(self, cur: Any, *, user_id: str, memory_id: UUID) -> MemoryRecord:
        """Прочитать запись под `FOR UPDATE`."""
        await cur.execute(
            f'SELECT {_COLUMNS} FROM app.memories WHERE memory_id = %s AND user_id = %s AND deleted_at IS NULL FOR UPDATE',
            (memory_id, user_id),
        )
        row = await cur.fetchone()
        if row is None:
            raise NotFoundError('Запись памяти не найдена.')
        return _to_record(row)

    async def _bump(self, conn: AsyncConnection[Any], user_id: str) -> None:
        """Увеличить memory_revision пользователя."""
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO app.memory_user_state
                    (user_id, memory_revision, memory_epoch, epoch_updated_at, updated_at)
                VALUES (%s, 1, 0, NULL, NOW())
                ON CONFLICT (user_id) DO UPDATE
                   SET memory_revision = app.memory_user_state.memory_revision + 1,
                       updated_at = NOW()
                """,
                (user_id,),
            )


def _insert_values(record: MemoryRecord) -> tuple[Any, ...]:
    """Параметры INSERT в порядке `_COLUMNS`."""
    return (
        record.memory_id,
        record.logical_id,
        record.revision,
        record.user_id,
        record.kind.value,
        record.slot_key,
        Jsonb(record.value) if record.value is not None else None,
        record.content,
        record.scope_type.value,
        record.scope_id,
        record.origin_type.value,
        record.assertion_mode.value,
        record.confirmation_state.value,
        record.status.value,
        Jsonb(list(record.source_refs)),
        record.supersedes_id,
        record.is_pinned,
        record.observed_at,
        record.valid_from,
        record.valid_to,
        record.review_after,
        record.expires_at,
        record.run_id,
        record.source_segment_id,
        record.extractor_version,
        record.schema_version,
        record.policy_version,
        record.memory_epoch,
        record.created_at,
        record.deleted_at,
    )
