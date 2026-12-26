"""PostgreSQL-реализация durable run core (`app.runs` / `app.run_events`).

Использует существующий пул `psycopg_pool.AsyncConnectionPool` из
`PostgresPersistenceRuntime` (схема `app` указывается явно в SQL, поэтому `search_path`
пула не важен). Политика claim/lease остаётся в `application`; здесь — атомарные запросы.

Ключевые решения:
    * `claim` выполняется одним `UPDATE ... WHERE ... RETURNING`, поэтому два worker'а
      не могут захватить запуск одновременно (без SELECT-then-UPDATE гонок);
    * идемпотентность команды опирается на частичный уникальный индекс
      `(conversation_id, idempotency_key)`: нарушение → возвращаем существующую запись;
    * события вставляются с `ON CONFLICT (event_id) DO NOTHING` (доставка повторяема);
    * время всегда приходит снаружи (`now`), что делает тесты детерминированными.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.application.events import TERMINAL_RUN_STATUSES, RunStatus
from src.application.runs.policy import ACTIVE_RUN_STATUSES
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from src.application.runs.dto import RunEventRecord, RunRecord

_log = get_logger(__name__)

#: Терминальные статусы (переходы после них запрещены).
_TERMINAL_STATUSES: tuple[str, ...] = tuple(status.value for status in TERMINAL_RUN_STATUSES)

#: Статусы, при которых lease снимается: терминальные и пауза на подтверждение.
_RELEASE_LEASE_STATUSES: tuple[str, ...] = (*_TERMINAL_STATUSES, RunStatus.AWAITING_DECISION.value)

#: Статусы, занимающие разговор: один активный run на conversation.
_ACTIVE_STATUSES: tuple[str, ...] = tuple(status.value for status in ACTIVE_RUN_STATUSES)

#: Статусы, из которых отмена/TTL могут закрыть запуск без владельца lease.
_OWNERLESS_FINALIZE_STATUSES: tuple[str, ...] = (
    RunStatus.ACCEPTED.value,
    RunStatus.AWAITING_DECISION.value,
)

#: Колонки `app.runs` в порядке, который ожидает `RunRecord`.
_RUN_COLUMN_NAMES = (
    'run_id',
    'conversation_id',
    'thread_id',
    'user_id',
    'agent_id',
    'status',
    'provider',
    'model',
    'reasoning',
    'goal_id',
    'execution_class',
    'required_credentials',
    'idempotency_key',
    'command_fingerprint',
    'attempt',
    'resume_count',
    'leased_by',
    'lease_expires_at',
    'cancel_requested_at',
    'steer_requested_at',
    'last_seq',
    'resume_payload',
    'error_code',
    'error_message',
    'created_at',
    'updated_at',
    'started_at',
    'finished_at',
    'trace_id',
    'trace_parent',
    'requested_model',
    'requested_reasoning',
    'gearshift_gear',
)

_COLUMNS = ', '.join(_RUN_COLUMN_NAMES)

#: Те же колонки с алиасом `r` для запросов, где рядом есть `app.run_events`.
_RUN_COLUMNS_R = ', '.join(f'r.{name}' for name in _RUN_COLUMN_NAMES)

_ROW_TO_RECORD_KEYS = (
    'run_id',
    'conversation_id',
    'thread_id',
    'user_id',
    'agent_id',
    'provider',
    'model',
    'reasoning',
    'goal_id',
    'execution_class',
    'required_credentials',
    'idempotency_key',
    'attempt',
    'resume_count',
    'leased_by',
    'lease_expires_at',
    'cancel_requested_at',
    'steer_requested_at',
    'last_seq',
    'resume_payload',
    'error_code',
    'error_message',
    'created_at',
    'updated_at',
    'started_at',
    'finished_at',
    'trace_id',
    'trace_parent',
    'requested_model',
    'requested_reasoning',
    'gearshift_gear',
)


def _to_record(row: dict[str, Any]) -> RunRecord:
    """Преобразовать строку `app.runs` в `RunRecord`."""
    from src.application.runs.dto import RunRecord  # noqa: PLC0415 - локально: модуль не тянет DTO на импорте

    payload: dict[str, Any] = {key: row.get(key) for key in _ROW_TO_RECORD_KEYS}
    payload['status'] = RunStatus(str(row['status']))
    payload['required_credentials'] = tuple(str(item) for item in (row.get('required_credentials') or ()))
    for key in ('requested_model', 'requested_reasoning', 'gearshift_gear'):
        if payload.get(key) is None:
            payload[key] = ''
    return RunRecord(**payload)


def _positive_or_none(value: int | None) -> int | None:
    """Считать `0`/отрицательный лимит отсутствием ограничения."""
    return value if value is not None and value > 0 else None


def _json(payload: dict[str, Any]) -> str:
    """Сериализовать payload в JSON (JSONB принимает строку)."""
    import json  # noqa: PLC0415 - дешёвый импорт, используется только в этом месте

    return json.dumps(payload, ensure_ascii=False)


def _to_event(row: dict[str, Any]) -> RunEventRecord:
    """Преобразовать строку `app.run_events` в `RunEventRecord`."""
    from src.application.events import EventKind  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости
    from src.application.runs.dto import RunEventRecord  # noqa: PLC0415 - локально: модуль не тянет DTO на импорте

    payload = row['payload']
    if isinstance(payload, str):
        import json  # noqa: PLC0415 - ленивый импорт опциональной/тяжёлой зависимости

        payload = json.loads(payload)
    return RunEventRecord(
        run_id=str(row['run_id']),
        seq=int(row['seq']),
        event_id=str(row['event_id']),
        kind=EventKind(str(row['kind'])),
        payload=dict(payload or {}),
        schema_version=int(row['schema_version']),
    )


__all__ = ['PostgresRunEventStore', 'PostgresRunFinalizer', 'PostgresRunRepository']


from src.infrastructure.persistence.runs.run_event_store_postgres import (  # noqa: E402 - реэкспорт после helpers
    PostgresRunEventStore,
)
from src.infrastructure.persistence.runs.run_finalizer_postgres import (  # noqa: E402 - реэкспорт после helpers
    PostgresRunFinalizer,
)
from src.infrastructure.persistence.runs.run_repository_postgres import (  # noqa: E402 - реэкспорт после helpers
    PostgresRunRepository,
)
