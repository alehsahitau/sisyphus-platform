"""PostgreSQL-каталог пользовательских LLM-провайдеров (без секретов)."""

# ruff: noqa: S608 - SQL статический, подставляется только константа списка колонок.

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from src.application.errors import NotFoundError
from src.domain.llm_provider import LLMCompatibility, UserLLMProvider

if TYPE_CHECKING:
    from psycopg_pool import AsyncConnectionPool

__all__ = ['PostgresUserLLMProviderRepository']

_COLUMNS = (
    'provider_id, user_id, label, base_url, compatibility, default_model, models, '
    'allow_private, enabled, created_at, updated_at'
)


class PostgresUserLLMProviderRepository:
    """Durable-каталог провайдеров в `app.user_llm_providers`."""

    def __init__(self, *, pool: AsyncConnectionPool[Any]) -> None:
        """Привязать к общему пулу."""
        self._pool = pool

    async def list_for_user(self, *, user_id: str) -> list[UserLLMProvider]:
        """Вернуть провайдеров пользователя."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.user_llm_providers WHERE user_id = %s ORDER BY updated_at DESC',
                (user_id,),
            )
            rows = await cur.fetchall()
        return [_to_provider(row) for row in rows]

    async def get(self, *, user_id: str, provider_id: str) -> UserLLMProvider | None:
        """Вернуть провайдера владельца."""
        async with self._pool.connection() as conn, conn.cursor() as cur:
            await cur.execute(
                f'SELECT {_COLUMNS} FROM app.user_llm_providers WHERE user_id = %s AND provider_id = %s',
                (user_id, provider_id),
            )
            row = await cur.fetchone()
        return _to_provider(row) if row is not None else None

    async def create(self, provider: UserLLMProvider) -> UserLLMProvider:
        """Сохранить провайдера."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO app.user_llm_providers (
                    provider_id, user_id, label, base_url, compatibility, default_model,
                    models, allow_private, enabled, created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING provider_id
                """,
                _params(provider),
            )
        return provider

    async def update(self, provider: UserLLMProvider) -> UserLLMProvider:
        """Обновить настройки провайдера."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                """
                UPDATE app.user_llm_providers
                SET label = %s, base_url = %s, compatibility = %s, default_model = %s,
                    models = %s, allow_private = %s, enabled = %s, updated_at = %s
                WHERE user_id = %s AND provider_id = %s
                RETURNING provider_id
                """,
                (
                    provider.label,
                    provider.base_url,
                    provider.compatibility.value,
                    provider.default_model,
                    Jsonb(list(provider.models)),
                    provider.allow_private,
                    provider.enabled,
                    provider.updated_at,
                    provider.user_id,
                    provider.provider_id,
                ),
            )
            row = await cur.fetchone()
        if row is None:
            raise NotFoundError('Провайдер не найден.')
        return provider

    async def delete(self, *, user_id: str, provider_id: str) -> bool:
        """Удалить провайдера; `False`, если его не было."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor() as cur:
            await cur.execute(
                'DELETE FROM app.user_llm_providers WHERE user_id = %s AND provider_id = %s',
                (user_id, provider_id),
            )
            return bool(cur.rowcount > 0)


def _params(provider: UserLLMProvider) -> tuple[Any, ...]:
    """Параметры вставки в порядке колонок."""
    return (
        provider.provider_id,
        provider.user_id,
        provider.label,
        provider.base_url,
        provider.compatibility.value,
        provider.default_model,
        Jsonb(list(provider.models)),
        provider.allow_private,
        provider.enabled,
        provider.created_at,
        provider.updated_at,
    )


def _to_provider(row: Any) -> UserLLMProvider:
    """Преобразовать строку БД в доменного провайдера."""
    data = row if isinstance(row, dict) else dict(zip(_COLUMNS.split(', '), row, strict=False))
    models = data.get('models') or []
    return UserLLMProvider(
        provider_id=str(data['provider_id']),
        user_id=str(data['user_id']),
        label=str(data['label']),
        base_url=str(data['base_url']),
        compatibility=LLMCompatibility(str(data['compatibility'])),
        default_model=str(data.get('default_model') or ''),
        models=tuple(str(item) for item in models),
        allow_private=bool(data.get('allow_private')),
        enabled=bool(data.get('enabled')),
        created_at=data.get('created_at'),
        updated_at=data.get('updated_at'),
    )
