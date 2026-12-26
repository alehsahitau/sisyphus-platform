"""LISTEN/NOTIFY: HMAC-канал, короткий сигнал, конфиг и эмиссия в транзакции."""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from pydantic import ValidationError

from src.application.events import EventKind, RunStatus
from src.application.runs.dto import RunEventRecord
from src.domain.notification import Notification, NotificationArtifactType, NotificationKind
from src.domain.trigger import TriggerRun, TriggerRunStatus
from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.config.listen_notify import ListenNotifyConfig
from src.infrastructure.persistence.notifications.postgres import PostgresNotificationRepository
from src.infrastructure.persistence.pg_notify import (
    MAX_SIGNAL_BYTES,
    PgNotifyPublisher,
    channel_for_user,
    encode_signal,
)
from src.infrastructure.persistence.runs.run_event_store_postgres import PostgresRunEventStore
from src.infrastructure.persistence.runs.run_finalizer_postgres import PostgresRunFinalizer
from src.infrastructure.persistence.runs.run_repository_postgres import PostgresRunRepository
from src.infrastructure.persistence.triggers.trigger_repository_postgres import PostgresUserTriggerRepository

NOW = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)
_SECRET = 'test-secret'  # noqa: S105 - тестовый секрет подписи канала


class _ScriptedCursor:
    """Курсор, записывающий SQL и отдающий заранее заданные строки."""

    def __init__(self, rows: list[Any] | None = None, *, fetchall_rows: list[Any] | None = None) -> None:
        self.queries: list[tuple[str, Any]] = []
        self._rows = deque(rows or [])
        self._fetchall_rows = list(fetchall_rows or [])

    async def __aenter__(self) -> _ScriptedCursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((query, params))

    async def fetchone(self) -> Any:
        return self._rows.popleft() if self._rows else None

    async def fetchall(self) -> list[Any]:
        return list(self._fetchall_rows)


class _Transaction:
    async def __aenter__(self) -> _Transaction:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _Connection:
    def __init__(self, cursor: _ScriptedCursor) -> None:
        self._cursor = cursor
        self.transactions = 0

    async def __aenter__(self) -> _Connection:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def transaction(self) -> _Transaction:
        self.transactions += 1
        return _Transaction()

    def cursor(self) -> _ScriptedCursor:
        return self._cursor


class _Pool:
    def __init__(self, connection: _Connection) -> None:
        self._connection = connection

    def connection(self) -> _Connection:
        return self._connection


def _pool(connection: _Connection) -> Any:
    """Отдать fake-пул как `Any` для конструкторов адаптеров."""
    return _Pool(connection)


def _notification_row(notification_id: str = 'ntf_1') -> dict[str, Any]:
    return {
        'notification_id': notification_id,
        'user_id': 'user-a',
        'kind': NotificationKind.GOAL_READY.value,
        'artifact_type': NotificationArtifactType.GOAL.value,
        'artifact_id': 'goal-1',
        'created_at': NOW,
        'read_at': None,
    }


def _run_row() -> dict[str, Any]:
    return {
        'run_id': 'run-1',
        'conversation_id': 'conv-1',
        'thread_id': 'conv-1',
        'user_id': 'user-a',
        'agent_id': 'assistant',
        'status': RunStatus.COMPLETED.value,
        'provider': '',
        'model': '',
        'reasoning': '',
        'goal_id': '',
        'execution_class': 'interactive',
        'required_credentials': [],
        'idempotency_key': None,
        'command_fingerprint': None,
        'attempt': 1,
        'resume_count': 0,
        'leased_by': None,
        'lease_expires_at': None,
        'cancel_requested_at': None,
        'steer_requested_at': None,
        'last_seq': 1,
        'resume_payload': None,
        'error_code': None,
        'error_message': None,
        'created_at': NOW,
        'updated_at': NOW,
        'started_at': NOW,
        'finished_at': NOW,
        'trace_id': None,
        'trace_parent': None,
    }


def _event() -> RunEventRecord:
    return RunEventRecord(
        run_id='run-1',
        seq=1,
        event_id='evt-1',
        kind=EventKind.RUN_TERMINAL,
        payload={'status': 'completed'},
    )


def test_channel_is_deterministic_hmac_without_open_user_id() -> None:
    """Канал ≤63 байт, детерминирован, зависит от секрета и не содержит user_id."""
    first = channel_for_user('user-a', 'secret-1')
    second = channel_for_user('user-a', 'secret-1')
    other_user = channel_for_user('user-b', 'secret-1')
    other_secret = channel_for_user('user-a', 'secret-2')

    assert first == second
    assert first != other_user
    assert first != other_secret
    assert len(first.encode('utf-8')) <= 63
    assert 'user-a' not in first
    assert first.startswith('sisyphus_u_')
    with pytest.raises(ValueError, match='Секрет'):
        channel_for_user('user-a', '')
    with pytest.raises(ValueError, match='user_id'):
        channel_for_user('', 'secret')


def test_signal_is_short_and_contains_no_user_id() -> None:
    """Сигнал JSON ≤256 байт, без PII и без user_id."""
    payload = encode_signal('run.terminal', entity_id='run-1', seq=12)
    assert len(payload.encode('utf-8')) <= MAX_SIGNAL_BYTES
    assert 'user_id' not in payload
    assert 'run-1' in payload
    assert (
        encode_signal('notification.created', entity_id='ntf_1')
        == '{"entity_id":"ntf_1","kind":"notification.created"}'
    )
    with pytest.raises(ValueError, match='вид'):
        encode_signal('Bad Kind')
    with pytest.raises(ValueError, match='entity_id'):
        encode_signal('run.terminal', entity_id='a' * 129)
    with pytest.raises(ValueError, match='seq'):
        encode_signal('run.terminal', seq=-1)


async def test_publisher_emits_pg_notify_only_when_active() -> None:
    """Выключенный эмиттер не пишет; включённый вызывает pg_notify с HMAC-каналом."""
    disabled_cursor = _ScriptedCursor()
    disabled = PgNotifyPublisher(enabled=False, secret=_SECRET)
    assert (
        await disabled.emit(cast('Any', disabled_cursor), user_id='user-a', kind='run.status', entity_id='run-1')
        is False
    )
    assert disabled_cursor.queries == []

    cursor = _ScriptedCursor()
    active = PgNotifyPublisher(enabled=True, secret=_SECRET)
    emitted = await active.emit(cast('Any', cursor), user_id='user-a', kind='run.terminal', entity_id='run-1', seq=3)
    assert emitted is True
    query, params = cursor.queries[0]
    assert 'pg_notify' in query
    assert params[0] == channel_for_user('user-a', _SECRET)
    assert 'user-a' not in params[1]
    assert '"seq":3' in params[1]


async def test_notification_repository_emits_only_on_real_insert_in_transaction() -> None:
    """pg_notify уходит только при реальном INSERT и внутри транзакции."""
    publisher = PgNotifyPublisher(enabled=True, secret=_SECRET)
    cursor = _ScriptedCursor(rows=[_notification_row()])
    connection = _Connection(cursor)
    repository = PostgresNotificationRepository(pool=_pool(connection), notify=publisher)
    notification = Notification(
        notification_id='ntf_1',
        user_id='user-a',
        kind=NotificationKind.GOAL_READY,
        artifact_type=NotificationArtifactType.GOAL,
        artifact_id='goal-1',
        created_at=NOW,
    )
    await repository.create(notification)
    assert connection.transactions == 1
    assert any('pg_notify' in query for query, _ in cursor.queries)
    notify_params = next(params for query, params in cursor.queries if 'pg_notify' in query)
    assert 'user-a' not in notify_params[1]
    assert 'ntf_1' in notify_params[1]

    conflict_cursor = _ScriptedCursor(rows=[None, _notification_row()])
    conflict_repo = PostgresNotificationRepository(pool=_pool(_Connection(conflict_cursor)), notify=publisher)
    await conflict_repo.create(notification)
    assert not any('pg_notify' in query for query, _ in conflict_cursor.queries)


async def test_run_event_store_emits_one_signal_per_batch_in_transaction() -> None:
    """append пишет один сигнал на батч после обновления курсора."""
    publisher = PgNotifyPublisher(enabled=True, secret=_SECRET)
    cursor = _ScriptedCursor(
        rows=[
            {'last_seq': 0, 'leased_by': 'worker', 'attempt': 1, 'user_id': 'user-a'},
            {'seq': 1},
            {'seq': 2},
        ]
    )
    connection = _Connection(cursor)
    store = PostgresRunEventStore(pool=_pool(connection), notify=publisher)
    events = [
        _event(),
        RunEventRecord(run_id='run-1', seq=2, event_id='evt-2', kind=EventKind.RUN_TERMINAL, payload={}),
    ]
    last_seq = await store.append(events)
    assert last_seq == 2
    notify_queries = [(query, params) for query, params in cursor.queries if 'pg_notify' in query]
    assert len(notify_queries) == 1
    assert notify_queries[0][1][0] == channel_for_user('user-a', _SECRET)
    assert 'run-1' in notify_queries[0][1][1]


async def test_run_finalizer_emits_terminal_signal_in_transaction() -> None:
    """Финализатор отправляет сигнал run.terminal в той же транзакции."""
    publisher = PgNotifyPublisher(enabled=True, secret=_SECRET)
    cursor = _ScriptedCursor(
        rows=[
            {'user_id': 'user-a'},
            {'last_seq': 0},
            _run_row(),
        ]
    )
    connection = _Connection(cursor)
    finalizer = PostgresRunFinalizer(pool=_pool(connection), notify=publisher)
    stored = await finalizer.finalize(
        run_id='run-1',
        worker_id='worker',
        status=RunStatus.COMPLETED,
        event=_event(),
        now=NOW,
        attempt=1,
    )
    assert stored is not None
    notify_queries = [(query, params) for query, params in cursor.queries if 'pg_notify' in query]
    assert len(notify_queries) == 1
    assert 'run.terminal' in notify_queries[0][1][1]


async def test_trigger_repository_sql_contract_uses_skip_locked_and_unique_conflict() -> None:
    """claim_due использует FOR UPDATE SKIP LOCKED; insert_run — ON CONFLICT."""
    cursor = _ScriptedCursor()
    repository = PostgresUserTriggerRepository(pool=_pool(_Connection(cursor)))
    await repository.claim_due(now=NOW, limit=5)
    claim_sql = cursor.queries[0][0]
    assert 'FOR UPDATE SKIP LOCKED' in claim_sql
    assert 'next_fire_at <= %s' in claim_sql

    cursor.queries.clear()
    await repository.insert_run(
        TriggerRun(
            trigger_run_id='trun_1',
            trigger_id='trg_1',
            user_id='user-a',
            scheduled_for=NOW,
            status=TriggerRunStatus.STARTED,
        )
    )
    insert_sql = cursor.queries[0][0]
    assert 'ON CONFLICT (trigger_id, scheduled_for) DO NOTHING' in insert_sql


async def test_run_repository_requeue_emits_status_signal_in_transaction() -> None:
    """Возобновление HITL отправляет run.status той же транзакцией."""
    publisher = PgNotifyPublisher(enabled=True, secret=_SECRET)
    row = _run_row()
    row['status'] = RunStatus.ACCEPTED.value
    cursor = _ScriptedCursor(rows=[row])
    connection = _Connection(cursor)
    repository = PostgresRunRepository(pool=_pool(connection), notify=publisher)
    stored = await repository.requeue(run_id='run-1', decisions=[{'type': 'approve'}], now=NOW)
    assert stored is not None
    assert connection.transactions == 1
    notify_queries = [(query, params) for query, params in cursor.queries if 'pg_notify' in query]
    assert len(notify_queries) == 1
    assert notify_queries[0][1][0] == channel_for_user('user-a', _SECRET)
    assert 'run.status' in notify_queries[0][1][1]


@pytest.fixture
def _isolated_config(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Изолировать env/dotenv и кэш конфигов для ListenNotifyConfig."""
    for name in ('APPLICATION_KEY', 'REFLEX_SECRET_KEY', 'LISTEN_NOTIFY_SECRET', 'LISTEN_NOTIFY_ENABLED'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    clear_config_cache()
    yield
    clear_config_cache()


@pytest.mark.usefixtures('_isolated_config')
def test_listen_notify_config_defaults_and_secret_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Дефолты безопасны; секрет берётся из LISTEN_NOTIFY_SECRET, затем APPLICATION_KEY/REFLEX."""
    monkeypatch.setenv('APP_ENV', 'test')
    clear_config_cache()
    config = ListenNotifyConfig.load()
    assert config.enabled is False
    assert config.reconcile_interval_seconds == 12.0
    assert config.resolved_secret() == ''

    monkeypatch.setenv('REFLEX_SECRET_KEY', 'reflex-secret')
    assert config.resolved_secret() == 'reflex-secret'
    monkeypatch.setenv('APPLICATION_KEY', 'app-key')
    assert config.resolved_secret() == 'app-key'
    monkeypatch.setenv('LISTEN_NOTIFY_SECRET', 'own-secret')
    clear_config_cache()
    configured = ListenNotifyConfig.load()
    assert configured.resolved_secret() == 'own-secret'

    with pytest.raises(ValidationError):
        ListenNotifyConfig(reconcile_interval_seconds=5.0)


@pytest.mark.usefixtures('_isolated_config')
def test_listen_notify_prod_requires_secret_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """В prod enabled=true без секрета запрещён инвариантом; с секретом загружается."""
    monkeypatch.setenv('APP_ENV', 'prod')
    monkeypatch.setenv('LISTEN_NOTIFY_ENABLED', 'true')
    clear_config_cache()
    with pytest.raises(ValueError, match='LISTEN_NOTIFY_SECRET'):
        ListenNotifyConfig.load()

    monkeypatch.setenv('LISTEN_NOTIFY_SECRET', 'prod-secret')
    clear_config_cache()
    config = ListenNotifyConfig.load()
    assert config.enabled is True
    assert config.resolved_secret() == 'prod-secret'
