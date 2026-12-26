"""PostgreSQL-репозиторий Secret Vault (`app.user_secrets`).

Все запросы owner-scoped: `user_id` входит в каждый `WHERE`, поэтому чужая
строка не читается, не отзывается и не обновляется. Открытое значение секрета
здесь не появляется — только конверт и метаданные.
"""

# ruff: noqa: S608 - SQL статический, подставляется только константа списка колонок.

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.application.secrets.ports import SealedSecret, UserSecretRecord
from src.domain.secrets_vault import SecretScope, coerce_secret_scope

if TYPE_CHECKING:
    from datetime import datetime

    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresUserSecretRepository']

_COLUMNS = (
    'secret_id',
    'user_id',
    'scope',
    'binding_key',
    'display_hint',
    'ciphertext',
    'nonce',
    'wrapped_dek',
    'kek_version',
    'allowed_hosts',
    'created_at',
    'updated_at',
    'last_used_at',
    'revoked_at',
)
_COLUMN_LIST = ', '.join(_COLUMNS)
_INSERT_PARAMS = ', '.join(['%s'] * len(_COLUMNS))


class PostgresUserSecretRepository:
    """Durable-хранилище записей Secret Vault в `app.user_secrets`."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Привязать репозиторий к общему пулу приложения."""
        self._pool = pool

    async def list_for_user(self, *, user_id: str, include_revoked: bool = False) -> list[UserSecretRecord]:
        """Вернуть секреты владельца; по умолчанию только активные."""
        revoked_filter = '' if include_revoked else ' AND revoked_at IS NULL'
        query = (
            f'SELECT {_COLUMN_LIST} FROM app.user_secrets '
            f'WHERE user_id = %s{revoked_filter} '
            'ORDER BY updated_at DESC, secret_id ASC'
        )
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(query, (user_id,))
            rows = await cur.fetchall()
        return [_to_record(row) for row in rows]

    async def get(self, *, user_id: str, secret_id: str) -> UserSecretRecord | None:
        """Вернуть строку владельца (включая отозванную) либо `None`."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_COLUMN_LIST} FROM app.user_secrets WHERE user_id = %s AND secret_id = %s',
                (user_id, secret_id),
            )
            row = await cur.fetchone()
        return _to_record(row) if row is not None else None

    async def get_active_by_binding(
        self,
        *,
        user_id: str,
        scope: SecretScope,
        binding_key: str,
    ) -> UserSecretRecord | None:
        """Вернуть активную строку привязки владельца."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_COLUMN_LIST} FROM app.user_secrets '
                'WHERE user_id = %s AND scope = %s AND binding_key = %s AND revoked_at IS NULL',
                (user_id, scope.value, binding_key),
            )
            row = await cur.fetchone()
        return _to_record(row) if row is not None else None

    async def upsert(self, record: UserSecretRecord) -> UserSecretRecord:
        """Вставить запись или обновить активную строку той же привязки."""
        query = (
            f'INSERT INTO app.user_secrets ({_COLUMN_LIST}) VALUES ({_INSERT_PARAMS}) '
            'ON CONFLICT (user_id, scope, binding_key) WHERE revoked_at IS NULL DO UPDATE SET '
            'display_hint = EXCLUDED.display_hint, '
            'ciphertext = EXCLUDED.ciphertext, '
            'nonce = EXCLUDED.nonce, '
            'wrapped_dek = EXCLUDED.wrapped_dek, '
            'kek_version = EXCLUDED.kek_version, '
            'allowed_hosts = EXCLUDED.allowed_hosts, '
            'updated_at = EXCLUDED.updated_at, '
            'last_used_at = COALESCE(EXCLUDED.last_used_at, app.user_secrets.last_used_at), '
            'revoked_at = NULL '
            f'RETURNING {_COLUMN_LIST}'
        )
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(query, _params(record))
            row = await cur.fetchone()
        if row is None:
            return record
        return _to_record(row)

    async def revoke(self, *, user_id: str, secret_id: str, revoked_at: datetime) -> bool:
        """Отозвать активный секрет владельца; `False`, если менять нечего."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                'UPDATE app.user_secrets SET revoked_at = %s, updated_at = %s '
                'WHERE user_id = %s AND secret_id = %s AND revoked_at IS NULL '
                'RETURNING secret_id',
                (revoked_at, revoked_at, user_id, secret_id),
            )
            row = await cur.fetchone()
        return row is not None

    async def touch(self, *, user_id: str, secret_id: str, used_at: datetime) -> None:
        """Обновить `last_used_at` активного секрета владельца."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                'UPDATE app.user_secrets SET last_used_at = %s '
                'WHERE user_id = %s AND secret_id = %s AND revoked_at IS NULL',
                (used_at, user_id, secret_id),
            )


def _params(record: UserSecretRecord) -> tuple[Any, ...]:
    """Параметры вставки в порядке `_COLUMNS`."""
    return (
        record.secret_id,
        record.user_id,
        coerce_secret_scope(record.scope).value,
        record.binding_key,
        record.display_hint,
        record.sealed.ciphertext,
        record.sealed.nonce,
        record.sealed.wrapped_dek,
        record.sealed.kek_version,
        list(record.allowed_hosts),
        record.created_at,
        record.updated_at,
        record.last_used_at,
        record.revoked_at,
    )


def _to_record(row: Any) -> UserSecretRecord:
    """Преобразовать строку БД в запись Secret Vault."""
    data = row if isinstance(row, dict) else dict(zip(_COLUMNS, row, strict=False))
    return UserSecretRecord(
        secret_id=str(data['secret_id']),
        user_id=str(data['user_id']),
        scope=coerce_secret_scope(str(data['scope'])),
        binding_key=str(data['binding_key']),
        display_hint=str(data['display_hint']),
        sealed=SealedSecret(
            ciphertext=bytes(data['ciphertext']),
            nonce=bytes(data['nonce']),
            wrapped_dek=bytes(data['wrapped_dek']),
            kek_version=int(data['kek_version']),
        ),
        allowed_hosts=tuple(str(item) for item in (data.get('allowed_hosts') or ())),
        created_at=data['created_at'],
        updated_at=data['updated_at'],
        last_used_at=data.get('last_used_at'),
        revoked_at=data.get('revoked_at'),
    )
