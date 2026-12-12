"""PostgreSQL: атомарный счётчик поиска и каталог LLM-провайдеров."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import asyncpg
import pytest

from src.application.errors import ForbiddenError
from src.domain.llm_provider import LLMCompatibility, UserLLMProvider
from src.infrastructure.persistence import (
    PostgresUserLLMProviderRepository,
    PostgresWebSearchUsageRepository,
)

_NOW = datetime(2026, 11, 6, tzinfo=UTC)


def _register_cleanup(registry: Any, *, user_id: str, conversation: str) -> None:
    """Удалить пользователя и разговор; счётчик уходит каскадом."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.conversations WHERE conversation_id = $1', conversation)
            await connection.execute('DELETE FROM app.user_llm_providers WHERE user_id = $1', user_id)
            await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _seed(pool: Any, *, user_id: str, conversation: str) -> None:
    """Создать владельца и разговор для FK счётчика."""
    async with pool.connection() as conn:
        await conn.execute(
            """
            INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash)
            VALUES (%s, %s, 'user', 'registered', 'x')
            ON CONFLICT (user_id) DO NOTHING
            """,
            (user_id, f'{user_id}-login'),
        )
        await conn.execute(
            """
            INSERT INTO app.conversations (conversation_id, user_id, thread_id, agent_id, title)
            VALUES (%s, %s, %s, 'assistant', 'test')
            ON CONFLICT (conversation_id) DO NOTHING
            """,
            (conversation, user_id, conversation),
        )


def test_web_search_usage_claim_is_atomic(
    test_dsn: str,
    run_namespace: Any,
    cleanup_registry: Any,
    pg_pool_factory: Any,
    selector_run: Any,
) -> None:
    """Параллельные claim выдают уникальные номера, чужой пользователь отклонён."""
    user_id = run_namespace.user()
    conversation = run_namespace.conversation()

    async def _run() -> None:
        pool = await pg_pool_factory()
        try:
            await _seed(pool, user_id=user_id, conversation=conversation)
            _register_cleanup(cleanup_registry, user_id=user_id, conversation=conversation)
            repository = PostgresWebSearchUsageRepository(pool=pool)
            ordinals = await asyncio.gather(
                *(repository.claim(conversation_id=conversation, user_id=user_id) for _ in range(10))
            )
            assert sorted(ordinals) == list(range(1, 11))
            with pytest.raises(ForbiddenError):
                await repository.claim(conversation_id=conversation, user_id='other-user')
        finally:
            await pool.close()

    selector_run(_run())


def test_user_llm_provider_ownership(
    test_dsn: str,
    run_namespace: Any,
    cleanup_registry: Any,
    pg_pool_factory: Any,
    selector_run: Any,
) -> None:
    """Провайдер виден владельцу и невидим другому пользователю."""
    user_id = run_namespace.user()
    conversation = run_namespace.conversation()

    async def _run() -> None:
        pool = await pg_pool_factory()
        try:
            await _seed(pool, user_id=user_id, conversation=conversation)
            _register_cleanup(cleanup_registry, user_id=user_id, conversation=conversation)
            repository = PostgresUserLLMProviderRepository(pool=pool)
            provider = UserLLMProvider(
                provider_id=f'p{uuid4().hex[:10]}',
                user_id=user_id,
                label='OpenCode Zen',
                base_url='https://opencode.ai/zen/v1',
                compatibility=LLMCompatibility.OPENAI_CHAT,
                default_model='glm-5.3',
                models=('glm-5.3', 'kimi-k3'),
                created_at=_NOW,
                updated_at=_NOW,
            )
            await repository.create(provider)
            assert (await repository.get(user_id=user_id, provider_id=provider.provider_id)) is not None
            assert (await repository.get(user_id='other-user', provider_id=provider.provider_id)) is None
            assert await repository.delete(user_id='other-user', provider_id=provider.provider_id) is False
            assert await repository.delete(user_id=user_id, provider_id=provider.provider_id) is True
        finally:
            await pool.close()

    selector_run(_run())
