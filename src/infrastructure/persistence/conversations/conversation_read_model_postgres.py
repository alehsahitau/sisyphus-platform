"""PostgreSQL read-модель разговора: состояние, снимок и список для `/api/v1`.

Read-модель — осознанный CQRS-слой: она читает `app.conversations`,
`app.messages`, `app.runs`, `app.run_events`, `app.proposals` и
`app.run_messages` из модуля разговоров, а запись остаётся в своих
репозиториях. Снимок собирается одной транзакцией `REPEATABLE READ READ ONLY`,
поэтому все части описывают один момент MVCC.

ACL встроен в SQL: `user_id` фильтруется в каждом чтении, tombstone
(`deleted_at IS NOT NULL`) и чужой разговор возвращают `None`, чтобы граница
отвечала единым `not_found`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.application.approvals.dto import ProposalStatus
from src.application.conversations.dto import (
    CONVERSATION_KIND_CHAT,
    ConversationRecord,
    ConversationState,
    ConversationSummary,
    RunRef,
    SessionSearchHit,
)
from src.application.conversations.read_models import ConversationSnapshot
from src.application.events import RunStatus
from src.application.runs.policy import ACTIVE_RUN_STATUSES
from src.application.subagent_tasks.common import BACKGROUND_TASKS_WINDOW, background_tasks_revision
from src.domain.subagent_task import DELIVERABLE_SUBAGENT_TASK_STATUSES
from src.infrastructure.persistence.conversations.fork_store_postgres import (
    HIDDEN_SPECULATIVE_BRANCH_SQL,
    select_fork_view,
)
from src.infrastructure.persistence.conversations.history_store_postgres import _conversation, _message
from src.infrastructure.persistence.hitl.hitl_store_postgres import _PROPOSAL_COLUMNS, _to_proposal
from src.infrastructure.persistence.runs.run_store_postgres import _COLUMNS, _to_event, _to_record
from src.infrastructure.persistence.sql_visibility import (
    SEARCH_CONVERSATION_KINDS_SQL,
    visible_message_predicate,
)

if TYPE_CHECKING:
    from psycopg_pool import AsyncConnectionPool

    from src.application.approvals.dto import Proposal
    from src.application.runs.dto import RunEventRecord, RunRecord

_ACTIVE_RUN_STATUS_VALUES: tuple[str, ...] = tuple(status.value for status in ACTIVE_RUN_STATUSES)
_DELIVERABLE_TASK_STATUS_VALUES: tuple[str, ...] = tuple(
    sorted(status.value for status in DELIVERABLE_SUBAGENT_TASK_STATUSES)
)
_PENDING = ProposalStatus.PENDING.value

#: Граница pending-предложений в снимке: столько же, сколько в user-scoped выборке.
_MAX_PENDING_PROPOSALS = 200

__all__ = ['PostgresConversationReadModel']


class PostgresConversationReadModel:
    """Read-модель разговора поверх общего пула `psycopg`."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Сохранить пул; соединение берётся на одно чтение."""
        self._pool = pool

    async def list_conversations(self, *, user_id: str, limit: int) -> tuple[ConversationSummary, ...]:
        """Вернуть строки списка с `last_message_seq` одним запросом."""
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                f"""
                SELECT c.conversation_id,
                       c.title,
                       c.agent_id,
                       c.created_at,
                       c.updated_at,
                       COALESCE(m.last_seq, 0) AS last_seq
                  FROM app.conversations AS c
                  LEFT JOIN LATERAL (
                      SELECT MAX(seq) AS last_seq
                        FROM app.messages
                       WHERE conversation_id = c.conversation_id
                         AND {visible_message_predicate()}
                  ) AS m ON TRUE
                 WHERE c.user_id = %s
                   AND c.deleted_at IS NULL
                   AND c.conversation_kind = 'chat'
                   AND {HIDDEN_SPECULATIVE_BRANCH_SQL}
                 ORDER BY c.updated_at DESC, c.conversation_id DESC
                 LIMIT %s
                """,  # noqa: S608 - подставляется константа колонок и условие скрытности веток
                (user_id, max(0, limit)),
            )
            rows = await cur.fetchall()
        return tuple(
            ConversationSummary(
                conversation_id=str(row['conversation_id']),
                title=str(row.get('title') or ''),
                agent_id=str(row.get('agent_id') or ''),
                created_at=row.get('created_at'),
                updated_at=row.get('updated_at'),
                last_message_seq=int(row.get('last_seq') or 0),
            )
            for row in rows
        )

    async def search_conversations_by_title(
        self,
        *,
        user_id: str,
        title_pattern: str,
        limit: int,
    ) -> tuple[SessionSearchHit, ...]:
        """Найти живые разговоры владельца по заголовку (chat и research).

        ACL и исключение tombstone встроены в SQL; `title_pattern` уже
        экранирован сервисом, поэтому `%` и `_` из запроса ищутся буквально.
        Возвращаются только метаданные разговора, без сообщений.
        """
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                f"""
                SELECT c.conversation_id, c.title, c.updated_at, c.conversation_kind
                  FROM app.conversations AS c
                 WHERE c.user_id = %s
                   AND c.deleted_at IS NULL
                   AND c.conversation_kind IN ({SEARCH_CONVERSATION_KINDS_SQL})
                   AND {HIDDEN_SPECULATIVE_BRANCH_SQL}
                   AND c.title ILIKE %s ESCAPE '\\'
                 ORDER BY c.updated_at DESC, c.conversation_id DESC
                 LIMIT %s
                """,  # noqa: S608 - подставляется условие скрытности веток, значения — параметры
                (user_id, title_pattern, max(0, limit)),
            )
            rows = await cur.fetchall()
        return tuple(
            SessionSearchHit(
                conversation_id=str(row['conversation_id']),
                title=str(row.get('title') or ''),
                updated_at=row.get('updated_at'),
                conversation_kind=str(row.get('conversation_kind') or CONVERSATION_KIND_CHAT),
            )
            for row in rows
        )

    async def read_state(self, *, conversation_id: str, actor_user_id: str) -> ConversationState | None:
        """Вернуть состояние разговора одним SQL-оператором.

        Все части приходят из одного снимка MVCC: отдельная транзакция не нужна,
        один оператор атомарен. LATERAL-выборки активного и последнего запуска
        фильтруют `user_id` владельца, поэтому чужой запуск не попадёт в
        состояние даже при ошибке в проверке выше.
        """
        async with self._pool.connection() as conn:
            cur = await conn.execute(
                f"""
                SELECT c.updated_at AS updated_at,
                       COALESCE(m.last_seq, 0) AS last_seq,
                       a.run_id AS active_run_id,
                       a.status AS active_status,
                       a.last_seq AS active_last_seq,
                       l.run_id AS latest_run_id,
                       l.status AS latest_status,
                       l.last_seq AS latest_last_seq,
                       COALESCE(p.ids, '{{}}') AS pending_ids,
                       COALESCE(q.cnt, 0) AS queue_count,
                       COALESCE(bt.active_count, 0) AS background_active,
                       COALESCE(bt.undelivered_count, 0) AS background_undelivered,
                       COALESCE(bt.task_count, 0) AS background_count,
                       bt.updated_at AS background_updated_at
                  FROM app.conversations AS c
                  LEFT JOIN LATERAL (
                      SELECT MAX(seq) AS last_seq
                        FROM app.messages
                       WHERE conversation_id = c.conversation_id
                         AND {visible_message_predicate()}
                  ) AS m ON TRUE
                  LEFT JOIN LATERAL (
                      SELECT r.run_id, r.status, r.last_seq
                        FROM app.runs AS r
                       WHERE r.conversation_id = c.conversation_id
                         AND r.user_id = %s
                         AND r.status = ANY(%s::text[])
                       ORDER BY r.created_at DESC, r.run_id DESC
                       LIMIT 1
                  ) AS a ON TRUE
                  LEFT JOIN LATERAL (
                      SELECT r.run_id, r.status, r.last_seq
                        FROM app.runs AS r
                       WHERE r.conversation_id = c.conversation_id
                         AND r.user_id = %s
                       ORDER BY r.created_at DESC, r.run_id DESC
                       LIMIT 1
                  ) AS l ON TRUE
                  LEFT JOIN LATERAL (
                      SELECT array_agg(p.proposal_id ORDER BY p.action_index, p.proposal_id) AS ids
                        FROM app.proposals AS p
                       WHERE p.run_id = a.run_id AND p.status = %s
                  ) AS p ON TRUE
                  LEFT JOIN LATERAL (
                      SELECT count(*) AS cnt
                        FROM app.run_messages AS rm
                       WHERE rm.run_id = a.run_id AND rm.state = 'queued'
                  ) AS q ON TRUE
                  LEFT JOIN LATERAL (
                      SELECT count(*) FILTER (WHERE t.status = 'active') AS active_count,
                             count(*) FILTER (
                                 WHERE t.status = ANY(%s::text[])
                                   AND t.delivered_generation < t.settled_generation
                             ) AS undelivered_count,
                             count(*) AS task_count,
                             MAX(t.updated_at) AS updated_at
                        FROM (
                            SELECT t.status, t.delivered_generation, t.settled_generation, t.updated_at
                              FROM app.subagent_tasks AS t
                             WHERE t.parent_conversation_id = c.conversation_id
                               AND t.user_id = %s
                             ORDER BY t.created_at DESC, t.task_id DESC
                             LIMIT %s
                        ) AS t
                  ) AS bt ON TRUE
                 WHERE c.conversation_id = %s
                   AND c.user_id = %s
                   AND c.deleted_at IS NULL
                   AND c.conversation_kind = 'chat'
                """,  # noqa: S608 - подставляется только константа условия видимости сообщений
                (
                    actor_user_id,
                    list(_ACTIVE_RUN_STATUS_VALUES),
                    actor_user_id,
                    _PENDING,
                    list(_DELIVERABLE_TASK_STATUS_VALUES),
                    actor_user_id,
                    BACKGROUND_TASKS_WINDOW,
                    conversation_id,
                    actor_user_id,
                ),
            )
            row = await cur.fetchone()
        if row is None:
            return None
        active_run = _run_ref(row.get('active_run_id'), row.get('active_status'), row.get('active_last_seq'))
        latest_run = _run_ref(row.get('latest_run_id'), row.get('latest_status'), row.get('latest_last_seq'))
        background_active = int(row.get('background_active') or 0)
        background_undelivered = int(row.get('background_undelivered') or 0)
        return ConversationState(
            conversation_id=conversation_id,
            message_seq=int(row.get('last_seq') or 0),
            updated_at=row.get('updated_at'),
            deleted=False,
            active_run=active_run,
            latest_run=latest_run,
            pending_proposal_ids=tuple(str(item) for item in (row.get('pending_ids') or ())),
            queue_count=int(row.get('queue_count') or 0),
            background_tasks_active=background_active,
            background_tasks_undelivered=background_undelivered,
            background_tasks_revision=background_tasks_revision(
                count=int(row.get('background_count') or 0),
                active=background_active,
                undelivered=background_undelivered,
                updated_at=row.get('background_updated_at'),
            ),
        )

    async def read_snapshot(
        self,
        *,
        conversation_id: str,
        actor_user_id: str,
        message_limit: int,
        event_limit: int,
        after_seq: int,
    ) -> ConversationSnapshot | None:
        """Собрать снимок одной транзакцией `REPEATABLE READ READ ONLY`.

        `SET TRANSACTION` — первый оператор блока: режим задаётся SQL-ом, потому
        что psycopg 3 не принимает `isolation_level` в `Connection.transaction()`.
        `READ ONLY` исключает случайную запись из read-пути.
        """
        async with self._pool.connection() as conn, conn.transaction():
            await conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            conversation = await self._select_conversation(conn, conversation_id, actor_user_id)
            if conversation is None:
                return None
            fork = await select_fork_view(conn, conversation_id)
            message_seq = await self._select_message_seq(conn, conversation_id)
            fetched = await self._select_message_page(conn, conversation_id, message_seq, message_limit + 1)
            has_more = len(fetched) > message_limit
            messages = fetched[-message_limit:] if has_more else fetched
            next_before_seq = messages[0].seq if has_more and messages else None
            active = await self._select_run(conn, conversation_id, actor_user_id, active_only=True)
            latest = await self._select_run(conn, conversation_id, actor_user_id, active_only=False)
            events: tuple[RunEventRecord, ...] = ()
            proposals: tuple[Proposal, ...] = ()
            queue_count = 0
            if active is not None:
                events = await self._select_events(conn, active.run_id, after_seq, event_limit)
                proposals = await self._select_pending_proposals(conn, active.run_id)
                queue_count = await self._select_queue_count(conn, active.run_id)
        next_seq = events[-1].seq if events else after_seq
        return ConversationSnapshot(
            conversation=conversation,
            messages=tuple(messages),
            has_more_messages=has_more,
            next_before_seq=next_before_seq,
            message_seq=message_seq,
            active_run=active,
            latest_run=latest,
            events=events,
            next_seq=next_seq,
            pending_proposals=proposals,
            queue_count=queue_count,
            fork=fork,
        )

    async def _select_conversation(
        self, conn: Any, conversation_id: str, actor_user_id: str
    ) -> ConversationRecord | None:
        """Прочитать разговор владельца; tombstone и чужой — `None`."""
        cur = await conn.execute(
            """
            SELECT conversation_id, user_id, thread_id, agent_id, title, conversation_kind, created_at, updated_at
              FROM app.conversations
             WHERE conversation_id = %s
               AND user_id = %s
               AND deleted_at IS NULL
               AND conversation_kind = 'chat'
            """,
            (conversation_id, actor_user_id),
        )
        row = await cur.fetchone()
        return _conversation(row) if row is not None else None

    async def _select_message_seq(self, conn: Any, conversation_id: str) -> int:
        """Вернуть `MAX(seq)` видимой истории (`0`, если сообщений нет)."""
        cur = await conn.execute(
            f"""
            SELECT COALESCE(MAX(seq), 0) AS last_seq
              FROM app.messages
             WHERE conversation_id = %s
               AND {visible_message_predicate()}
            """,  # noqa: S608 - подставляется только константа условия видимости
            (conversation_id,),
        )
        row = await cur.fetchone()
        return int(row['last_seq']) if row is not None else 0

    async def _select_message_page(self, conn: Any, conversation_id: str, message_seq: int, limit: int) -> list[Any]:
        """Вернуть последние `limit` видимых сообщений (курсор в начало разговора)."""
        cur = await conn.execute(
            f"""
            SELECT conversation_id, message_id, run_id, role, content, caveat, metadata, seq, created_at
              FROM (
                  SELECT conversation_id, message_id, run_id, role, content, caveat, metadata, seq, created_at
                    FROM app.messages
                   WHERE conversation_id = %s AND seq < %s
                     AND {visible_message_predicate()}
                   ORDER BY seq DESC
                   LIMIT %s
              ) AS recent
             ORDER BY seq ASC
            """,  # noqa: S608 - подставляется только константа условия видимости
            (conversation_id, message_seq + 1, max(0, limit)),
        )
        rows = await cur.fetchall()
        return [_message(row) for row in rows]

    async def _select_run(
        self, conn: Any, conversation_id: str, actor_user_id: str, *, active_only: bool
    ) -> RunRecord | None:
        """Вернуть активный либо последний запуск владельца разговора."""
        status_clause = 'AND r.status = ANY(%s::text[])' if active_only else ''
        params: tuple[Any, ...] = (
            (conversation_id, actor_user_id, list(_ACTIVE_RUN_STATUS_VALUES))
            if active_only
            else (conversation_id, actor_user_id)
        )
        cur = await conn.execute(
            f"""
            SELECT {_COLUMNS}
              FROM app.runs AS r
             WHERE r.conversation_id = %s AND r.user_id = %s {status_clause}
             ORDER BY r.created_at DESC, r.run_id DESC
             LIMIT 1
            """,  # noqa: S608 - подставляется только константа списка колонок и фиксированный фрагмент
            params,
        )
        row = await cur.fetchone()
        return _to_record(row) if row is not None else None

    async def _select_events(self, conn: Any, run_id: str, after_seq: int, limit: int) -> tuple[RunEventRecord, ...]:
        """Вернуть страницу журнала активного запуска."""
        cur = await conn.execute(
            """
            SELECT run_id, seq, event_id, kind, schema_version, payload
              FROM app.run_events
             WHERE run_id = %s AND seq > %s
             ORDER BY seq
             LIMIT %s
            """,
            (run_id, after_seq, max(0, limit)),
        )
        rows = await cur.fetchall()
        return tuple(_to_event(row) for row in rows)

    async def _select_pending_proposals(self, conn: Any, run_id: str) -> tuple[Proposal, ...]:
        """Вернуть pending-предложения запуска в порядке `action_index`."""
        cur = await conn.execute(
            f"""
            SELECT {_PROPOSAL_COLUMNS}
              FROM app.proposals
             WHERE run_id = %s AND status = %s
             ORDER BY action_index, proposal_id
             LIMIT %s
            """,  # noqa: S608 - подставляется только константа списка колонок
            (run_id, _PENDING, _MAX_PENDING_PROPOSALS),
        )
        rows = await cur.fetchall()
        return tuple(_to_proposal(row) for row in rows)

    async def _select_queue_count(self, conn: Any, run_id: str) -> int:
        """Сколько сообщений ещё не доставлено в активный запуск."""
        cur = await conn.execute(
            "SELECT count(*) AS cnt FROM app.run_messages WHERE run_id = %s AND state = 'queued'",
            (run_id,),
        )
        row = await cur.fetchone()
        return int(row['cnt']) if row is not None else 0


def _run_ref(run_id: object, status: object, last_seq: object = -1) -> RunRef | None:
    """Собрать ссылку на запуск из колонок LATERAL."""
    if run_id is None or status is None:
        return None
    return RunRef(
        run_id=str(run_id),
        status=RunStatus(str(status)),
        last_seq=last_seq if isinstance(last_seq, int) else -1,
    )
