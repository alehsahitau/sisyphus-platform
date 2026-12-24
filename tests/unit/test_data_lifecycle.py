"""Удаление данных: аккаунт, права владельца и идемпотентность."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from src.application.conversations.dto import ConversationRecord
from src.application.errors import (
    AccountDeletedError,
    DeletionLedgerError,
    DeletionUnavailableError,
    ForbiddenError,
)
from src.application.events import RunStatus
from src.application.identity.data_lifecycle import DeleteAccountUseCase
from src.application.runs.dto import RunRecord
from src.infrastructure.persistence import (
    DeclarativeMemoryStoreAdapter,
    FileDeletionLedger,
    PostgresStoreCleaner,
)
from tests.support.container import build_test_container
from tests.support.storage import (
    InMemoryAccountData,
    InMemoryConversationRepository,
    InMemoryRunRepository,
)

if TYPE_CHECKING:
    from pathlib import Path

_USER = 'usr_life'
_OTHER = 'usr_other'


class _DurableAccountData(InMemoryAccountData):
    """In-memory адаптер, объявляющий durable-режим для проверки мутаций сценария."""

    @property
    def durable(self) -> bool:
        return True


class _Ledger:
    """Фейк внешнего реестра удалений с управляемым сбоем."""

    def __init__(self, *, failure: Exception | None = None) -> None:
        self.failure = failure
        self.appended: list[str] = []

    async def append(self, *, user_id: str, deleted_at: datetime) -> None:
        if self.failure is not None:
            raise self.failure
        self.appended.append(user_id)


class _OrderedAccountData(_DurableAccountData):
    """Фиксирует состояние реестра в момент удаления данных."""

    def __init__(self, ledger: _Ledger) -> None:
        super().__init__()
        self._ledger = ledger
        self.ledger_at_delete: list[tuple[str, ...]] = []

    async def delete_user_data(self, *, user_id: str) -> None:
        self.ledger_at_delete.append(tuple(self._ledger.appended))
        await super().delete_user_data(user_id=user_id)


async def test_delete_account_is_owner_only_and_idempotent() -> None:
    """Аккаунт удаляет только владелец; повтор идемпотентен."""
    data = _DurableAccountData()
    use_case = DeleteAccountUseCase(account_data=data, ledger=_Ledger())

    with pytest.raises(ForbiddenError):
        await use_case.execute(user_id=_USER, actor_user_id=_OTHER)
    assert data.deleted == set()

    await use_case.execute(user_id=_USER, actor_user_id=_USER)
    await use_case.execute(user_id=_USER, actor_user_id=_USER)
    assert data.deleted == {_USER}


class _Objects:
    """Внешнее хранилище: запоминает удалённые префиксы, остальное — заглушки."""

    def __init__(self, *, failure: Exception | None = None) -> None:
        self.prefixes: list[str] = []
        self._failure = failure

    async def put(self, key: str, data: bytes, *, content_type: str = '', sha256: str = '') -> None:
        raise AssertionError('put не ожидается в сценарии удаления')

    async def get(self, key: str) -> bytes | None:
        raise AssertionError('get не ожидается в сценарии удаления')

    async def delete(self, key: str) -> bool:
        raise AssertionError('delete не ожидается в сценарии удаления')

    async def delete_prefix(self, prefix: str) -> int:
        if self._failure is not None:
            raise self._failure
        self.prefixes.append(prefix)
        return 2

    async def exists(self, key: str) -> bool:
        raise AssertionError('exists не ожидается в сценарии удаления')


async def test_delete_account_clears_objects_after_rows(caplog: pytest.LogCaptureFixture) -> None:
    """S3-объекты аккаунта удаляются по `users/<id>/` и legacy `documents/<id>/`."""
    objects = _Objects()
    data = _DurableAccountData()
    use_case = DeleteAccountUseCase(account_data=data, ledger=_Ledger(), objects=objects)

    await use_case.execute(user_id=_USER, actor_user_id=_USER)

    assert objects.prefixes == [f'users/{_USER}/', f'documents/{_USER}/']


async def test_delete_account_survives_object_cleanup_failure(caplog: pytest.LogCaptureFixture) -> None:
    """Сбой очистки объектов не отменяет удаление данных и виден в логе."""
    objects = _Objects(failure=RuntimeError('s3 down'))
    data = _DurableAccountData()
    use_case = DeleteAccountUseCase(account_data=data, ledger=_Ledger(), objects=objects)

    with caplog.at_level(logging.ERROR):
        await use_case.execute(user_id=_USER, actor_user_id=_USER)

    assert data.deleted == {_USER}
    assert 'объекты удалённого аккаунта не очищены' in caplog.text


async def test_delete_account_records_ledger_before_removing_data() -> None:
    """Внешний реестр фиксирует удаление до мутации данных в PostgreSQL."""
    ledger = _Ledger()
    data = _OrderedAccountData(ledger)
    use_case = DeleteAccountUseCase(account_data=data, ledger=ledger)

    await use_case.execute(user_id=_USER, actor_user_id=_USER)
    await use_case.execute(user_id=_USER, actor_user_id=_USER)

    assert ledger.appended == [_USER, _USER]
    assert data.ledger_at_delete == [(_USER,), (_USER, _USER)]


async def test_delete_account_ledger_failure_blocks_deletion(caplog: pytest.LogCaptureFixture) -> None:
    """Сбой реестра — fail-closed: данные не удаляются, ошибка типизирована."""
    data = _DurableAccountData()
    ledger = _Ledger(failure=DeletionLedgerError('реестр недоступен'))
    use_case = DeleteAccountUseCase(account_data=data, ledger=ledger)

    with caplog.at_level(logging.ERROR), pytest.raises(DeletionLedgerError) as exc_info:
        await use_case.execute(user_id=_USER, actor_user_id=_USER)

    assert exc_info.value.code == 'deletion_ledger_unavailable'
    assert data.deleted == set()
    assert any(
        record.levelno == logging.ERROR
        and record.getMessage() == 'реестр удалений недоступен: удаление аккаунта не выполнено'
        for record in caplog.records
    )


async def test_delete_account_wraps_untyped_ledger_failure() -> None:
    """Любой сбой адаптера реестра приходит на границу как `DeletionLedgerError`."""
    data = _DurableAccountData()
    use_case = DeleteAccountUseCase(account_data=data, ledger=_Ledger(failure=OSError('disk full')))

    with pytest.raises(DeletionLedgerError):
        await use_case.execute(user_id=_USER, actor_user_id=_USER)

    assert data.deleted == set()


class _RuntimeCache:
    """Фейк кэша графов пользователя."""

    def __init__(self) -> None:
        self.invalidated: list[str] = []
        self.failure: Exception | None = None

    def invalidate(self, user_id: str) -> None:
        if self.failure is not None:
            raise self.failure
        self.invalidated.append(user_id)


class _Credentials:
    """Фейк сессионных ключей MCP."""

    def __init__(self) -> None:
        self.users: list[str] = []

    async def clear_server(self, *, user_id: str, server_id: str) -> None:
        return None

    async def clear_user(self, user_id: str) -> None:
        self.users.append(user_id)


async def test_delete_account_clears_runtime_state_after_removal() -> None:
    """Удаление аккаунта сбрасывает графы и сессионные ключи пользователя."""
    data = _DurableAccountData()
    cache = _RuntimeCache()
    credentials = _Credentials()
    use_case = DeleteAccountUseCase(
        account_data=data,
        ledger=_Ledger(),
        runtime_cache=cache,
        credentials=credentials,
    )

    await use_case.execute(user_id=_USER, actor_user_id=_USER)

    assert data.deleted == {_USER}
    assert cache.invalidated == [_USER]
    assert credentials.users == [_USER]


async def test_delete_account_rejection_leaves_runtime_state_untouched() -> None:
    """Чужой аккаунт не удаляется и не сбрасывает кэш владельца."""
    data = _DurableAccountData()
    cache = _RuntimeCache()
    credentials = _Credentials()
    use_case = DeleteAccountUseCase(
        account_data=data,
        ledger=_Ledger(),
        runtime_cache=cache,
        credentials=credentials,
    )

    with pytest.raises(ForbiddenError):
        await use_case.execute(user_id=_USER, actor_user_id=_OTHER)

    assert data.deleted == set()
    assert cache.invalidated == []
    assert credentials.users == []


async def test_runtime_bind_keeps_file_deletion_ledger(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Startup-проверки не подменяют внешний реестр: он не живёт в PostgreSQL."""
    monkeypatch.setenv('SISYPHUS_DELETION_LEDGER_DIR', str(tmp_path / 'deletions'))
    container = build_test_container()
    ledger = container.deletion_ledger

    assert isinstance(ledger, FileDeletionLedger)
    assert container.delete_account_use_case._ledger is ledger

    await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)

    assert container.delete_account_use_case._ledger is ledger
    await container.aclose()


async def test_delete_account_survives_runtime_cache_failure(caplog: pytest.LogCaptureFixture) -> None:
    """Сбой кэша не отменяет удаление и виден как ERROR, а ключи всё равно чистятся."""
    data = _DurableAccountData()
    cache = _RuntimeCache()
    cache.failure = RuntimeError('cache unavailable')
    credentials = _Credentials()
    use_case = DeleteAccountUseCase(
        account_data=data,
        ledger=_Ledger(),
        runtime_cache=cache,
        credentials=credentials,
    )

    with caplog.at_level(logging.ERROR):
        await use_case.execute(user_id=_USER, actor_user_id=_USER)

    assert data.deleted == {_USER}
    assert credentials.users == [_USER]
    assert any(
        record.levelno == logging.ERROR and record.getMessage() == 'кэш графов удалённого аккаунта не сброшен'
        for record in caplog.records
    )


async def test_delete_account_records_tombstone_and_threads() -> None:
    """Точка отзыва пишет tombstone и thread-ids до удаления прикладных строк."""
    data = InMemoryAccountData(thread_source=_thread_source)

    await data.delete_user_data(user_id=_USER)

    assert await data.is_user_deleted(user_id=_USER) is True
    assert await data.is_user_deleted(user_id=_OTHER) is False
    assert data.deleted_threads[_USER] == {'thr_1', 'thr_2'}


async def test_accept_after_tombstone_is_rejected() -> None:
    """Новый запуск удалённого пользователя не появляется даже как `accepted`."""
    data = InMemoryAccountData()
    runs = InMemoryRunRepository(tombstones=data)
    await data.delete_user_data(user_id=_USER)

    with pytest.raises(AccountDeletedError):
        await runs.accept_with_input(run=_run_record(), prompt='Разбери задачу')

    assert await runs.get(_run_id()) is None


async def test_conversation_upsert_after_tombstone_is_rejected() -> None:
    """История не пересоздаёт разговор удалённого пользователя после accept."""
    data = InMemoryAccountData()
    conversations = InMemoryConversationRepository(tombstones=data)
    await data.delete_user_data(user_id=_USER)
    now = datetime.now(tz=UTC)

    with pytest.raises(AccountDeletedError):
        await conversations.upsert(
            ConversationRecord(
                conversation_id='conv-tombstone',
                user_id=_USER,
                thread_id='thr-tombstone',
                agent_id='assistant',
                title='seed',
                created_at=now,
                updated_at=now,
            ),
            now=now,
        )

    assert await conversations.get('conv-tombstone') is None


async def _thread_source(user_id: str) -> tuple[str, ...]:
    """Фейковый источник thread-ids in-memory аккаунта."""
    del user_id
    return ('thr_1', 'thr_2')


def _run_id() -> str:
    """Идентификатор тестового запуска."""
    return 'run-tombstone'


def _run_record(*, user_id: str = _USER, status: RunStatus = RunStatus.ACCEPTED) -> RunRecord:
    """Собрать запись запуска для проверки приёма."""
    return RunRecord(
        run_id=_run_id(),
        conversation_id='conv-tombstone',
        thread_id='thr-tombstone',
        user_id=user_id,
        agent_id='assistant',
        status=status,
    )


async def test_delete_account_refuses_without_durable_storage() -> None:
    """In-memory аккаунт не удаляется: сценарий отказывает, данные не меняются."""
    data = InMemoryAccountData()
    cache = _RuntimeCache()
    credentials = _Credentials()
    ledger = _Ledger()
    use_case = DeleteAccountUseCase(
        account_data=data,
        ledger=ledger,
        runtime_cache=cache,
        credentials=credentials,
    )

    with pytest.raises(DeletionUnavailableError) as exc_info:
        await use_case.execute(user_id=_USER, actor_user_id=_USER)

    assert 'PostgreSQL' in exc_info.value.message
    assert data.deleted == set()
    assert ledger.appended == []
    assert cache.invalidated == []
    assert credentials.users == []


class _FakeStore:
    """Минимальный LangGraph store: фиксирует adelete."""

    def __init__(self) -> None:
        self.deleted: list[tuple[tuple[str, str], str]] = []

    async def adelete(self, namespace: tuple[str, str], key: str) -> None:
        self.deleted.append((namespace, key))


class _RecordingPurge:
    """Фейковый cleaner полной очистки Store."""

    def __init__(self, *, failure: Exception | None = None) -> None:
        self.failure = failure
        self.calls: list[str] = []

    async def delete_user_store(self, *, user_id: str) -> int:
        self.calls.append(user_id)
        if self.failure is not None:
            raise self.failure
        return 1


async def test_store_adapter_purges_all_schemas_through_cleaner() -> None:
    """Адаптер Store вызывает полную очистку, а не только adelete в search_path."""
    store = _FakeStore()
    purge = _RecordingPurge()
    adapter = DeclarativeMemoryStoreAdapter(store=store, purge=purge)  # ty: ignore[invalid-argument-type]  # тестовый двойник BaseStore

    await adapter.delete_user_legacy_memory(user_id=_USER)

    assert purge.calls == [_USER]
    assert store.deleted == [((_USER, 'profile'), 'AGENTS.md')]


async def test_store_adapter_reports_cleaner_failure() -> None:
    """Сбой полной очистки Store не маскируется: сценарий увидит незакрытую цель."""
    adapter = DeclarativeMemoryStoreAdapter(
        store=_FakeStore(),  # ty: ignore[invalid-argument-type]  # тестовый двойник BaseStore
        purge=_RecordingPurge(failure=RuntimeError('purge down')),
    )

    with pytest.raises(RuntimeError):
        await adapter.delete_user_legacy_memory(user_id=_USER)


class _FakeCursor:
    """Курсор, отвечающий на to_regclass и записывающий DELETE."""

    def __init__(self, present: set[str]) -> None:
        self._present = present
        self._last_present = False
        self.statements: list[tuple[str, tuple[object, ...] | None]] = []
        self.rowcount = 1

    async def __aenter__(self) -> _FakeCursor:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    async def execute(self, sql: str, params: tuple[object, ...] | None = None) -> None:
        self.statements.append((sql, params))
        if sql.startswith('SELECT to_regclass'):
            qualified = params[0] if params else None
            self._last_present = isinstance(qualified, str) and qualified in self._present

    async def fetchone(self) -> dict[str, bool]:
        return {'present': self._last_present}


class _FakeConnection:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor

    async def __aenter__(self) -> _FakeConnection:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    def transaction(self) -> _FakeConnection:
        return self

    def cursor(self) -> _FakeCursor:
        return self._cursor


class _FakePool:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor

    def connection(self) -> _FakeConnection:
        return _FakeConnection(self._cursor)


async def test_store_cleaner_deletes_both_langgraph_and_public_schemas() -> None:
    """Очистка Store чистит langgraph.store и public.store, а не одну схему search_path."""
    cursor = _FakeCursor({'langgraph.store', 'public.store'})
    cleaner = PostgresStoreCleaner(pool=_FakePool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула psycopg

    removed = await cleaner.delete_user_store(user_id=_USER)

    deletes = [sql for sql, _params in cursor.statements if sql.startswith('DELETE')]
    assert any('langgraph.store' in sql for sql in deletes)
    assert any('public.store' in sql for sql in deletes)
    assert all(params == (f'{_USER}.',) for sql, params in cursor.statements if sql.startswith('DELETE'))
    assert removed == 2
