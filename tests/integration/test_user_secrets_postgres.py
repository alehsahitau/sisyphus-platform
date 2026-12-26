"""Интеграционный контур Secret Vault на PostgreSQL: конверт, владелец, отзыв.

Объекты принадлежат namespace текущего прогона и удаляются cleanup-реестром
(каскад от `app.users`). Без `SISYPHUS_TEST_DATABASE_URL` тест пропускается.
"""

from __future__ import annotations

import base64
from typing import Any

import asyncpg
import pytest

from src.application.secrets.service import UserSecretsService
from src.domain.secrets_vault import (
    SecretScope,
    SecretVaultSecretNotFoundError,
    SecretVaultSecretRevokedError,
)
from src.infrastructure.persistence.secrets import PostgresUserSecretRepository
from src.infrastructure.security.secrets_vault import (
    KEK_ENV_PREFIX,
    EnvelopeSecretCipher,
    EnvKekProvider,
)

_SECRET = 'sk-integration-super-secret-123456'  # noqa: S105 - тестовое значение
_UPDATED = 'sk-integration-updated-secret-7890'


async def _seed_user(pool: Any, user_id: str) -> None:
    """Создать пользователя для FK `app.user_secrets`."""
    async with pool.connection() as conn, conn.cursor() as cur:
        await cur.execute(
            'INSERT INTO app.users (user_id, username, password_hash) VALUES (%s, %s, %s)',
            (user_id, user_id, 'integration'),
        )


def _register_cleanup(registry: Any, user_id: str) -> None:
    """Удалить пользователя и его секреты после теста."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.user_secrets WHERE user_id = $1', user_id)
            await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


def test_user_secrets_postgres_roundtrip_owner_isolation_and_revoke(
    test_dsn: str,
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """Секрет шифруется в БД, чужой владелец не читает, отзыв закрывает расшифровку."""
    owner = run_namespace.user('secrets-a')
    stranger = run_namespace.user('secrets-b')
    cipher = EnvelopeSecretCipher(
        kek_provider=EnvKekProvider(
            active_version=1,
            env={f'{KEK_ENV_PREFIX}1': base64.b64encode(b'z' * 32).decode('ascii')},
        )
    )

    async def _scenario() -> None:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _seed_user(pool, owner)
            _register_cleanup(cleanup_registry, owner)
            await _seed_user(pool, stranger)
            _register_cleanup(cleanup_registry, stranger)
            repository = PostgresUserSecretRepository(pool=pool)
            service = UserSecretsService(repository=repository, cipher=cipher)

            saved = await service.save_secret(
                owner,
                scope=SecretScope.LLM_PROVIDER,
                binding_key='openai',
                value=_SECRET,
                allowed_hosts=('api.openai.com',),
            )
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute(
                    'SELECT ciphertext, wrapped_dek FROM app.user_secrets WHERE user_id = %s AND secret_id = %s',
                    (owner, saved.secret_id),
                )
                raw = await cur.fetchone()
            assert raw is not None
            assert _SECRET.encode() not in bytes(raw['ciphertext'])
            assert (await service.resolve_secret(owner, saved.secret_id)).reveal() == _SECRET

            updated = await service.save_secret(
                owner,
                scope=SecretScope.LLM_PROVIDER,
                binding_key='openai',
                value=_UPDATED,
                allowed_hosts=('gateway.openai.com',),
            )
            assert updated.secret_id == saved.secret_id
            assert len(await service.list_secrets(owner)) == 1
            assert (await service.resolve_secret(owner, saved.secret_id)).reveal() == _UPDATED

            assert await service.get_metadata(stranger, saved.secret_id) is None
            assert await service.revoke_secret(stranger, saved.secret_id) is False
            with pytest.raises(SecretVaultSecretNotFoundError):
                await service.resolve_secret(stranger, saved.secret_id)

            assert await service.revoke_secret(owner, saved.secret_id) is True
            assert await service.revoke_secret(owner, saved.secret_id) is False
            with pytest.raises(SecretVaultSecretRevokedError):
                await service.resolve_secret(owner, saved.secret_id)
        finally:
            await pool.close()

    selector_run(_scenario())
