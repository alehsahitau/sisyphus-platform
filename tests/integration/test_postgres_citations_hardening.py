"""PostgreSQL W6A hardening citations памяти: A/B, удаление, sentinel и stale ревизия."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import asyncpg

from src.application.citations import (
    CITATION_DETAIL_STATUS_CHANGED,
    CITATION_DETAIL_STATUS_UNAVAILABLE,
    CITATION_STATUS_CONFIRMED,
    Citation,
    CitationCandidate,
    CitationDetailView,
    OwnerScopedCitationResolver,
)
from src.application.memory_workspace.policy import FileMemoryPolicy
from src.application.memory_workspace.service import MemoryWorkspaceService
from src.infrastructure.persistence import PostgresMemoryWorkspaceRepository

_NOW = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)


class _Content:
    """In-memory content plane для S3-совместимого контента памяти."""

    def __init__(self) -> None:
        self.objects: dict[str, str] = {}

    async def read_content(self, key: str) -> str | None:
        return self.objects.get(key)

    async def write_content(self, key: str, text: str) -> None:
        self.objects[key] = text

    async def delete(self, key: str) -> bool:
        return self.objects.pop(key, None) is not None

    async def delete_prefix(self, prefix: str) -> int:
        keys = [key for key in self.objects if key.startswith(prefix)]
        for key in keys:
            del self.objects[key]
        return len(keys)

    async def list_keys(self, prefix: str) -> list[str]:
        return sorted(key for key in self.objects if key.startswith(prefix))


def _register_cleanup(registry: Any, *, user_ids: tuple[str, ...]) -> None:
    """Удалить только пользователей текущего прогона (память уходит каскадом)."""

    async def _cleanup() -> None:
        connection = await asyncpg.connect(dsn=registry.dsn, timeout=3.0)
        try:
            for user_id in user_ids:
                await connection.execute('DELETE FROM app.users WHERE user_id = $1', user_id)
        finally:
            await connection.close()

    registry.register(_cleanup)


async def _create_users(pool: Any, *user_ids: str) -> None:
    async with pool.connection() as conn:
        for user_id in user_ids:
            await conn.execute(
                """
                INSERT INTO app.users (user_id, username, role, onboarding_status, password_hash)
                VALUES (%s, %s, 'user', 'registered', 'x')
                ON CONFLICT (user_id) DO NOTHING
                """,
                (user_id, f'{user_id}-login'),
            )


def _workspace(pool: Any, content: _Content) -> MemoryWorkspaceService:
    return MemoryWorkspaceService(
        repository=PostgresMemoryWorkspaceRepository(pool=pool),
        content=content,
        policy=FileMemoryPolicy(enabled=True),
        clock=lambda: _NOW,
    )


def _assert_unavailable_empty(detail: CitationDetailView) -> None:
    assert detail.status == CITATION_DETAIL_STATUS_UNAVAILABLE
    assert detail.label == ''
    assert detail.excerpt == ''
    assert detail.truncated is False


def test_citation_owner_isolation_ab_and_deletion_on_postgres(  # noqa: PLR0915 - сценарий A/B и удаления
    run_namespace: Any,
    pg_pool_factory: Any,
    cleanup_registry: Any,
    selector_run: Any,
) -> None:
    """A/B и удаление A на PostgreSQL: чужой unavailable, sentinel B сохранён."""
    ns = run_namespace
    owner = ns.user('cit-hard-a')
    foreign = ns.user('cit-hard-b')

    async def _scenario() -> dict[str, Any]:
        pool = await pg_pool_factory(max_size=2)
        try:
            await _create_users(pool, owner, foreign)
            _register_cleanup(cleanup_registry, user_ids=(owner, foreign))
            content = _Content()
            workspace = _workspace(pool, content)
            a_first = await workspace.save_file(
                owner,
                path='MEMORY.md',
                content='SENTINEL-ALPHA город Москва',
                expected_revision=None,
            )
            a_note = await workspace.save_file(
                owner,
                path='notes/prefs.md',
                content='SENTINEL-ALPHA краткие ответы',
                expected_revision=a_first.revision,
            )
            a_revision = a_note.revision
            assert a_revision is not None
            a_core_ref = f'memory:MEMORY.md@rev{a_revision}'
            a_note_ref = f'memory:notes/prefs.md@rev{a_revision}'

            resolver = OwnerScopedCitationResolver(file_memory=workspace)
            verified_core = await resolver.verify(
                user_id=owner,
                candidate=CitationCandidate(kind='memory', ref=a_core_ref),
            )
            assert verified_core == Citation(kind='memory', ref=a_core_ref, status=CITATION_STATUS_CONFIRMED)
            verified = await resolver.verify(
                user_id=owner,
                candidate=CitationCandidate(kind='memory', ref=a_note_ref),
            )
            assert verified is not None
            assert verified.status == CITATION_STATUS_CONFIRMED

            a_core = await resolver.resolve_detail(user_id=owner, kind='memory', ref=a_core_ref)
            a_note_detail = await resolver.resolve_detail(user_id=owner, kind='memory', ref=a_note_ref)
            foreign_before = await resolver.resolve_detail(user_id=foreign, kind='memory', ref=a_core_ref)
            missing = await resolver.resolve_detail(
                user_id=owner,
                kind='memory',
                ref=f'memory:notes/missing.md@rev{a_revision}',
            )

            b_first = await workspace.save_file(
                foreign,
                path='MEMORY.md',
                content='SENTINEL-BETA город Казань',
                expected_revision=None,
            )
            assert b_first.revision is not None
            b_core_ref = f'memory:MEMORY.md@rev{b_first.revision}'
            b_core = await resolver.resolve_detail(user_id=foreign, kind='memory', ref=b_core_ref)
            foreign_after = await resolver.resolve_detail(user_id=foreign, kind='memory', ref=a_core_ref)

            await workspace.set_controls(owner, read_paused=True)
            paused = await resolver.resolve_detail(user_id=owner, kind='memory', ref=a_core_ref)
            await workspace.set_controls(owner, read_paused=False)

            updated = await workspace.save_file(
                owner,
                path='MEMORY.md',
                content='SENTINEL-ALPHA обновлено',
                expected_revision=a_revision,
            )
            assert updated.revision is not None
            stale = await resolver.resolve_detail(user_id=owner, kind='memory', ref=a_core_ref)
            stale_verify = await resolver.verify(
                user_id=owner,
                candidate=CitationCandidate(kind='memory', ref=a_core_ref),
            )

            async with pool.connection() as conn:
                await conn.execute('DELETE FROM app.users WHERE user_id = %s', (owner,))
            deleted = await resolver.resolve_detail(user_id=owner, kind='memory', ref=a_core_ref)
            b_after_delete = await resolver.resolve_detail(user_id=foreign, kind='memory', ref=b_core_ref)

            return {
                'a_core': a_core,
                'a_note': a_note_detail,
                'foreign_before': foreign_before,
                'missing': missing,
                'b_core': b_core,
                'foreign_after': foreign_after,
                'paused': paused,
                'stale': stale,
                'stale_verify': stale_verify,
                'deleted': deleted,
                'b_after_delete': b_after_delete,
            }
        finally:
            await pool.close()

    result = selector_run(_scenario())

    assert result['a_core'].status == CITATION_STATUS_CONFIRMED
    assert 'SENTINEL-ALPHA' in result['a_core'].excerpt
    assert result['a_note'].status == CITATION_STATUS_CONFIRMED
    assert 'SENTINEL-ALPHA' in result['a_note'].excerpt
    _assert_unavailable_empty(result['foreign_before'])
    _assert_unavailable_empty(result['missing'])
    assert result['b_core'].status == CITATION_STATUS_CONFIRMED
    assert 'SENTINEL-BETA' in result['b_core'].excerpt
    assert 'SENTINEL-ALPHA' not in result['foreign_after'].excerpt
    _assert_unavailable_empty(result['paused'])
    assert result['stale'].status == CITATION_DETAIL_STATUS_CHANGED
    assert result['stale'].excerpt == ''
    assert result['stale_verify'] is None
    _assert_unavailable_empty(result['deleted'])
    assert result['b_after_delete'].status == CITATION_STATUS_CONFIRMED
    assert 'SENTINEL-BETA' in result['b_after_delete'].excerpt
