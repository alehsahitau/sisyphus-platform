# ruff: noqa: S105, S106 - тестовые идентификаторы и значения не являются секретами
"""SQL-контракт PostgreSQL-репозитория Secret Vault (фейковый пул, без БД)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from src.application.secrets.ports import SealedSecret, UserSecretRecord
from src.domain.secrets_vault import SecretScope
from src.infrastructure.persistence.secrets import PostgresUserSecretRepository

_NOW = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
_RECORD = UserSecretRecord(
    secret_id='secret-1',
    user_id='user-a',
    scope=SecretScope.LLM_PROVIDER,
    binding_key='openai',
    display_hint='sk-...3456',
    sealed=SealedSecret(ciphertext=b'cipher', nonce=b'n' * 12, wrapped_dek=b'w' * 60, kek_version=1),
    allowed_hosts=('api.openai.com',),
    created_at=_NOW,
    updated_at=_NOW,
)


class _NullTransaction:
    async def __aenter__(self) -> _NullTransaction:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False


class _Cursor:
    def __init__(self, *, rows: list[dict[str, Any]] | None = None, one: dict[str, Any] | None = None) -> None:
        self._rows = list(rows or [])
        self._one = one
        self.queries: list[tuple[str, Any]] = []
        self.rowcount = 1

    async def __aenter__(self) -> _Cursor:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    async def execute(self, query: str, params: Any = None) -> None:
        self.queries.append((query, params))

    async def fetchall(self) -> list[dict[str, Any]]:
        return self._rows

    async def fetchone(self) -> dict[str, Any] | None:
        return self._one


class _Connection:
    def __init__(self, cursor: _Cursor) -> None:
        self._cursor = cursor

    async def __aenter__(self) -> _Connection:
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    def transaction(self) -> _NullTransaction:
        return _NullTransaction()

    def cursor(self) -> _Cursor:
        return self._cursor


class _Pool:
    def __init__(self, cursor: _Cursor) -> None:
        self._connection = _Connection(cursor)

    def connection(self) -> _Connection:
        return self._connection


def _row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        'secret_id': _RECORD.secret_id,
        'user_id': _RECORD.user_id,
        'scope': _RECORD.scope.value,
        'binding_key': _RECORD.binding_key,
        'display_hint': _RECORD.display_hint,
        'ciphertext': _RECORD.sealed.ciphertext,
        'nonce': _RECORD.sealed.nonce,
        'wrapped_dek': _RECORD.sealed.wrapped_dek,
        'kek_version': _RECORD.sealed.kek_version,
        'allowed_hosts': list(_RECORD.allowed_hosts),
        'created_at': _NOW,
        'updated_at': _NOW,
        'last_used_at': None,
        'revoked_at': None,
    }
    row.update(overrides)
    return row


async def test_list_for_user_is_owner_scoped_and_filters_revoked() -> None:
    """Список фильтрует владельца и по умолчанию скрывает отозванные строки."""
    # Arrange
    cursor = _Cursor(rows=[_row()])
    repository = PostgresUserSecretRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]  # тестовый двойник пула

    # Act
    active = await repository.list_for_user(user_id='user-a')
    await repository.list_for_user(user_id='user-a', include_revoked=True)

    # Assert
    assert len(active) == 1
    assert active[0].sealed == _RECORD.sealed
    assert active[0].allowed_hosts == ('api.openai.com',)
    active_query, active_params = cursor.queries[0]
    assert 'WHERE user_id = %s' in active_query
    assert 'revoked_at IS NULL' in active_query
    assert active_params == ('user-a',)
    all_query, _ = cursor.queries[1]
    assert 'revoked_at IS NULL' not in all_query


async def test_get_and_active_binding_include_owner_in_where() -> None:
    """Чтение строки и активной привязки всегда ограничено владельцем."""
    # Arrange
    cursor = _Cursor(one=_row())
    repository = PostgresUserSecretRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]

    # Act
    found = await repository.get(user_id='user-a', secret_id='secret-1')
    active = await repository.get_active_by_binding(
        user_id='user-a',
        scope=SecretScope.LLM_PROVIDER,
        binding_key='openai',
    )

    # Assert
    assert found is not None
    assert active is not None
    get_query, get_params = cursor.queries[0]
    assert 'WHERE user_id = %s AND secret_id = %s' in get_query
    assert get_params == ('user-a', 'secret-1')
    binding_query, binding_params = cursor.queries[1]
    assert 'user_id = %s AND scope = %s AND binding_key = %s AND revoked_at IS NULL' in binding_query
    assert binding_params == ('user-a', 'llm_provider', 'openai')


async def test_get_returns_none_for_missing_or_foreign_row() -> None:
    """Отсутствующая или чужая строка не возвращается."""
    cursor = _Cursor(one=None)
    repository = PostgresUserSecretRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]

    assert await repository.get(user_id='user-b', secret_id='secret-1') is None
    assert (
        await repository.get_active_by_binding(
            user_id='user-b',
            scope=SecretScope.LLM_PROVIDER,
            binding_key='openai',
        )
        is None
    )


async def test_upsert_uses_partial_conflict_and_passes_sealed_bytes() -> None:
    """Upsert опирается на частичный UNIQUE и передаёт конверт, а не plaintext."""
    # Arrange
    cursor = _Cursor(one=_row())
    repository = PostgresUserSecretRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]

    # Act
    saved = await repository.upsert(_RECORD)

    # Assert
    assert saved.secret_id == 'secret-1'
    query, params = cursor.queries[0]
    assert 'ON CONFLICT (user_id, scope, binding_key) WHERE revoked_at IS NULL DO UPDATE SET' in query
    assert 'secret_id = EXCLUDED' not in query
    assert 'RETURNING' in query
    assert params[0] == 'secret-1'
    assert params[2] == 'llm_provider'
    assert params[5] == b'cipher'
    assert params[7] == b'w' * 60
    assert params[9] == ['api.openai.com']
    assert 'super-secret-value' not in str(params)


async def test_upsert_returns_input_when_returning_is_empty() -> None:
    """При пустом RETURNING адаптер возвращает переданную запись."""
    cursor = _Cursor(one=None)
    repository = PostgresUserSecretRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]

    assert await repository.upsert(_RECORD) == _RECORD


async def test_revoke_is_owner_scoped_and_idempotent_by_where() -> None:
    """Отзыв обновляет только активную строку владельца."""
    # Arrange
    cursor = _Cursor(one={'secret_id': 'secret-1'})
    repository = PostgresUserSecretRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]

    # Act
    first = await repository.revoke(user_id='user-a', secret_id='secret-1', revoked_at=_NOW)
    cursor._one = None
    second = await repository.revoke(user_id='user-a', secret_id='secret-1', revoked_at=_NOW)

    # Assert
    assert first is True
    assert second is False
    query, params = cursor.queries[0]
    assert 'WHERE user_id = %s AND secret_id = %s AND revoked_at IS NULL' in query
    assert params == (_NOW, _NOW, 'user-a', 'secret-1')


async def test_touch_updates_only_active_owner_secret() -> None:
    """Метка использования обновляется owner-scoped запросом активной строки."""
    cursor = _Cursor()
    repository = PostgresUserSecretRepository(pool=_Pool(cursor))  # ty: ignore[invalid-argument-type]

    await repository.touch(user_id='user-a', secret_id='secret-1', used_at=_NOW)

    query, params = cursor.queries[0]
    assert 'SET last_used_at = %s' in query
    assert 'WHERE user_id = %s AND secret_id = %s AND revoked_at IS NULL' in query
    assert params == (_NOW, 'user-a', 'secret-1')
