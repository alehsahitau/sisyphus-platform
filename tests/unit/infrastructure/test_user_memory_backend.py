"""Read-only backend `/memory/`: маршруты, path-safety, деградация и A/B scoping."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from deepagents.backends.protocol import FILE_NOT_FOUND

from src.agent_core.skills import PackagedSkillsBackend, build_agent_backend
from src.application.memory_workspace.policy import FileMemoryPolicy
from src.application.memory_workspace.service import MemoryWorkspaceService
from src.bootstrap.agents.product_memory import product_memory_root
from src.domain.user_storage import memory_object_key
from src.infrastructure.storage.user_memory_backend import UserMemoryBackend
from tests.support.storage.memory_workspace_store import (
    InMemoryMemoryContent,
    InMemoryMemoryWorkspaceRepository,
)

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


def _service(
    *,
    policy: FileMemoryPolicy | None = None,
    repository: Any | None = None,
    content: InMemoryMemoryContent | None = None,
) -> tuple[MemoryWorkspaceService, Any, InMemoryMemoryContent]:
    repo = repository if repository is not None else InMemoryMemoryWorkspaceRepository()
    store = content if content is not None else InMemoryMemoryContent()
    service = MemoryWorkspaceService(
        repository=repo,
        content=store,
        policy=policy or FileMemoryPolicy(enabled=True),
        clock=lambda: _NOW,
    )
    return service, repo, store


async def _seeded() -> tuple[MemoryWorkspaceService, Any, InMemoryMemoryContent]:
    service, repo, store = _service()
    await service.save_file(
        user_id='u1',
        path='MEMORY.md',
        content='# Core\nПлан проекта\n',
        expected_revision=None,
    )
    await service.save_file(
        user_id='u1',
        path='topics/notes.md',
        content='Заметка\nПлан: сроки\n',
        expected_revision=1,
    )
    return service, repo, store


async def test_read_ls_glob_grep_and_download_use_active_revision() -> None:
    service, _repo, _store = await _seeded()
    backend = UserMemoryBackend(service=service, user_id='u1')

    root = await backend.als('/')
    assert [entry['path'] for entry in root.entries or []] == ['/MEMORY.md', '/topics/']
    notes_size = len('Заметка\nПлан: сроки\n'.encode())
    assert (await backend.als('/topics')).entries == [{'path': '/topics/notes.md', 'is_dir': False, 'size': notes_size}]

    full = await backend.aread('/MEMORY.md')
    assert full.file_data is not None
    assert full.file_data['content'] == '# Core\nПлан проекта\n'
    assert (full.total_lines, full.start_line, full.end_line, full.next_offset) == (2, 1, 2, None)
    page = await backend.aread('/MEMORY.md', offset=1, limit=1)
    assert page.file_data is not None
    assert page.file_data['content'] == 'План проекта\n'
    assert (page.start_line, page.end_line, page.next_offset) == (2, 2, None)
    assert (await backend.aread('/missing.md')).error == FILE_NOT_FOUND

    matches = await backend.agrep('план', ignore_case=True)
    assert [(item['path'], item['line']) for item in matches.matches or []] == [
        ('/MEMORY.md', 2),
        ('/topics/notes.md', 2),
    ]
    capped = await backend.agrep('план', ignore_case=True, max_count=1)
    assert capped.truncated is True
    assert len(capped.matches or []) == 1
    scoped = await backend.agrep('План', path='/topics')
    assert [item['path'] for item in scoped.matches or []] == ['/topics/notes.md']

    globbed = await backend.aglob('*.md')
    assert [item['path'] for item in globbed.matches or []] == ['/MEMORY.md', '/topics/notes.md']
    assert [item['path'] for item in (await backend.aglob('*.md', path='/topics')).matches or []] == [
        '/topics/notes.md'
    ]

    downloaded = await backend.adownload_files(['/MEMORY.md', '/missing.md', '../secret'])
    assert downloaded[0].content == '# Core\nПлан проекта\n'.encode()
    assert downloaded[0].error is None
    assert downloaded[1].error == FILE_NOT_FOUND
    assert downloaded[2].error == 'invalid_path'


async def test_write_operations_are_read_only_and_snapshot_is_unchanged() -> None:
    service, repo, store = await _seeded()
    backend = UserMemoryBackend(service=service, user_id='u1')
    before = await service.get_snapshot('u1')
    writes = [
        await backend.awrite('/MEMORY.md', 'hacked'),
        await backend.aedit('/MEMORY.md', 'Core', 'Hacked'),
        await backend.adelete('/MEMORY.md'),
    ]

    assert all(item.error for item in writes)
    assert (await backend.aupload_files([('/new.md', b'x')]))[0].error
    assert await service.get_snapshot('u1') == before
    assert await repo.list_revisions(user_id='u1', limit=10) != []
    assert store.objects[memory_object_key('u1', 2, 'topics/notes.md')] == 'Заметка\nПлан: сроки\n'


async def test_disabled_paused_and_unavailable_return_structured_errors_without_content() -> None:
    service, repo, store = _service()
    await service.save_file(user_id='u1', path='MEMORY.md', content='secret memory', expected_revision=None)
    backend = UserMemoryBackend(service=service, user_id='u1')
    assert (await backend.aread('/MEMORY.md')).error is None

    await service.set_controls('u1', read_paused=True)
    assert (await backend.aread('/MEMORY.md')).error == 'memory_read_paused'
    assert (await backend.als('/')).error == 'memory_read_paused'
    assert (await backend.agrep('secret')).error == 'memory_read_paused'
    assert (await backend.aglob('*.md')).error == 'memory_read_paused'
    assert (await backend.adownload_files(['/MEMORY.md']))[0].error == 'memory_read_paused'
    await service.set_controls('u1', read_paused=False)
    assert (await backend.aread('/MEMORY.md')).error is None

    disabled = MemoryWorkspaceService(
        repository=repo,
        content=store,
        policy=FileMemoryPolicy(enabled=False),
        clock=lambda: _NOW,
    )
    disabled_backend = UserMemoryBackend(service=disabled, user_id='u1')
    for result in (
        await disabled_backend.aread('/MEMORY.md'),
        await disabled_backend.als('/'),
        await disabled_backend.agrep('secret'),
        await disabled_backend.aglob('*.md'),
    ):
        assert result.error == 'memory_disabled'

    store.fail_read = RuntimeError('s3 down')
    failed = await backend.aread('/MEMORY.md')
    assert failed.error == 'memory_unavailable'
    assert failed.file_data is None
    store.fail_read = None
    assert (await backend.aread('/MEMORY.md')).error is None


class _BrokenRepository(InMemoryMemoryWorkspaceRepository):
    """Репозиторий с недоступным control plane."""

    async def get_state(self, *, user_id: str) -> Any:
        del user_id
        raise ConnectionError('postgres down')


async def test_repository_error_maps_to_unavailable_without_raising() -> None:
    service, _repo, _store = _service(repository=_BrokenRepository())
    backend = UserMemoryBackend(service=service, user_id='u1')

    assert (await backend.aread('/MEMORY.md')).error == 'memory_unavailable'
    assert (await backend.als('/')).error == 'memory_unavailable'
    assert (await backend.agrep('x')).error == 'memory_unavailable'


async def test_path_traversal_and_invalid_paths_are_rejected_before_read() -> None:
    service, _repo, _store = await _seeded()
    backend = UserMemoryBackend(service=service, user_id='u1')
    bad_paths = ['/../secret.md', '/topics/../../x.md', '/a\\b.md', '/./x.md', '/x\x00.md', 'relative.md']

    for path in bad_paths:
        read = await backend.aread(path)
        ls_result = await backend.als(path)
        assert read.error == 'invalid_path', path
        assert ls_result.error == 'invalid_path', path
    assert (await backend.aread('/')).error == 'invalid_path'
    assert (await backend.als('/')).error is None
    for path in ('/../secret.md', '/a\\b.md', 'relative.md'):
        assert (await backend.agrep('x', path=path)).error == 'invalid_path'
        assert (await backend.aglob('*.md', path=path)).error == 'invalid_path'
    assert (await backend.aglob('../*.md')).error == 'invalid_glob'


async def test_user_scoping_isolates_memory_files() -> None:
    service, _repo, _store = _service()
    await service.save_file(user_id='alice', path='MEMORY.md', content='Alice secret', expected_revision=None)
    await service.save_file(user_id='bob', path='MEMORY.md', content='Bob secret', expected_revision=None)
    alice = UserMemoryBackend(service=service, user_id='alice')
    bob = UserMemoryBackend(service=service, user_id='bob')

    alice_page = await alice.aread('/MEMORY.md')
    bob_page = await bob.aread('/MEMORY.md')

    assert alice_page.file_data is not None
    assert bob_page.file_data is not None
    assert alice_page.file_data['content'] == 'Alice secret\n'
    assert bob_page.file_data['content'] == 'Bob secret\n'
    assert 'Alice' not in str(bob_page.file_data)
    assert (await bob.aread('/topics/private.md')).error == FILE_NOT_FOUND


async def test_composite_mounts_memory_and_product_routes_read_only() -> None:
    service, _repo, _store = await _seeded()
    memory_backend = UserMemoryBackend(service=service, user_id='u1')
    product_backend = PackagedSkillsBackend(
        root=product_memory_root(),
        read_only_error="Error: '/product-memory/' is read-only packaged content.",
    )
    composite = build_agent_backend(
        workspace_backend=PackagedSkillsBackend(),
        extra_routes={'/memory/': memory_backend, '/product-memory/': product_backend},
    )

    root_entries = await composite.als('/')
    assert {'/memory/', '/product-memory/', '/skills/'} <= {entry['path'] for entry in root_entries.entries or []}
    memory_entries = await composite.als('/memory/')
    assert [entry['path'] for entry in memory_entries.entries or []] == [
        '/memory/MEMORY.md',
        '/memory/topics/',
    ]
    page = await composite.aread('/memory/MEMORY.md')
    assert page.file_data is not None
    assert 'План проекта' in page.file_data['content']
    assert (await composite.awrite('/memory/new.md', 'x')).error
    grep = await composite.agrep('План', path='/memory/')
    assert [item['path'] for item in grep.matches or []] == ['/memory/MEMORY.md', '/memory/topics/notes.md']

    product_page = await composite.aread('/product-memory/PRODUCT.md')
    assert product_page.file_data is not None
    assert 'Продуктовая память' in product_page.file_data['content']
    assert (await composite.awrite('/product-memory/PRODUCT.md', 'x')).error
    skills_entries = await composite.als('/skills/')
    assert any(entry['path'].startswith('/skills/assistant/') for entry in skills_entries.entries or [])


async def test_empty_memory_is_not_error_on_ls_and_missing_on_read() -> None:
    service, _repo, _store = _service()
    backend = UserMemoryBackend(service=service, user_id='nobody')

    root = await backend.als('/')
    assert root.error is None
    assert root.entries == []
    assert (await backend.aread('/MEMORY.md')).error == FILE_NOT_FOUND
    assert (await backend.aglob('*.md')).matches == []
    assert (await backend.agrep('x')).matches == []
