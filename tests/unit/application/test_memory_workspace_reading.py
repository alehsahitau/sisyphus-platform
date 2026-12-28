"""Gated-чтение активной файловой памяти: один проход state/revision и статусы."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from tests.support.storage.memory_workspace_store import (
    InMemoryMemoryContent,
    InMemoryMemoryWorkspaceRepository,
)

from src.application.memory_workspace.dto import CoreMemoryStatus
from src.application.memory_workspace.policy import FileMemoryPolicy
from src.application.memory_workspace.reading import load_active_memory
from src.application.memory_workspace.service import MemoryWorkspaceService
from src.domain.user_storage import memory_object_key

if TYPE_CHECKING:
    from src.application.memory_workspace.dto import MemoryRevisionInfo, MemoryWorkspaceState

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


class _CountingRepository(InMemoryMemoryWorkspaceRepository):
    """Двойник control plane со счётчиками чтения состояния и ревизии."""

    def __init__(self) -> None:
        super().__init__()
        self.get_state_calls = 0
        self.ensure_state_calls = 0
        self.get_revision_calls = 0

    def reset_counts(self) -> None:
        self.get_state_calls = 0
        self.ensure_state_calls = 0
        self.get_revision_calls = 0

    async def get_state(self, *, user_id: str) -> MemoryWorkspaceState | None:
        self.get_state_calls += 1
        return await super().get_state(user_id=user_id)

    async def ensure_state(self, *, user_id: str, now: datetime) -> MemoryWorkspaceState:
        self.ensure_state_calls += 1
        return await super().ensure_state(user_id=user_id, now=now)

    async def get_revision(self, *, user_id: str, revision_id: int) -> MemoryRevisionInfo | None:
        self.get_revision_calls += 1
        return await super().get_revision(user_id=user_id, revision_id=revision_id)


def _policy(*, enabled: bool = True) -> FileMemoryPolicy:
    return FileMemoryPolicy(
        enabled=enabled,
        revision_history_limit=20,
        revision_retention_days=90,
        max_memory_file_bytes=100,
        core_max_chars=20,
        inbox_max_items=5,
    )


def _service(
    *,
    repository: _CountingRepository | None = None,
    content: InMemoryMemoryContent | None = None,
    policy: FileMemoryPolicy | None = None,
) -> tuple[MemoryWorkspaceService, _CountingRepository, InMemoryMemoryContent]:
    active_repository = repository or _CountingRepository()
    active_content = content or InMemoryMemoryContent()
    service = MemoryWorkspaceService(
        repository=active_repository,
        content=active_content,
        policy=policy or _policy(),
        clock=lambda: _NOW,
    )
    return service, active_repository, active_content


async def _seed_two_files(service: MemoryWorkspaceService) -> None:
    await service.save_file(user_id='u1', path='MEMORY.md', content='core', expected_revision=None)
    await service.save_file(user_id='u1', path='notes/goals.md', content='goal', expected_revision=1)


async def test_load_active_memory_reads_state_revision_and_files_once() -> None:
    """Состояние и ревизия читаются один раз до снимка; файлы S3 — без дублей."""
    service, repository, content = _service()
    await _seed_two_files(service)
    repository.reset_counts()
    content.read_calls.clear()

    active = await load_active_memory(service, 'u1')

    assert active.status is CoreMemoryStatus.OK
    assert active.snapshot is not None
    assert active.snapshot.revision == 2
    assert active.snapshot.files == {'MEMORY.md': 'core', 'notes/goals.md': 'goal'}
    assert active.core is not None
    assert active.core.text == 'core'
    assert repository.get_revision_calls == 1
    assert repository.ensure_state_calls == 0
    # Первое чтение — gate до S3, второе — обязательная перепроверка read_paused.
    assert repository.get_state_calls == 2
    assert sorted(content.read_calls) == sorted(
        [
            memory_object_key('u1', 2, 'MEMORY.md'),
            memory_object_key('u1', 2, 'notes/goals.md'),
        ]
    )


async def test_load_active_memory_empty_state_returns_empty_snapshot_without_s3() -> None:
    """Отсутствие состояния даёт пустой ok-снимок без S3 и без лишних чтений."""
    service, repository, content = _service()

    active = await load_active_memory(service, 'u1')

    assert active.status is CoreMemoryStatus.OK
    assert active.snapshot is not None
    assert active.snapshot.revision is None
    assert active.snapshot.files == {}
    assert active.core is not None
    assert active.core.active_revision is None
    assert repository.get_state_calls == 1
    assert repository.get_revision_calls == 0
    assert content.read_calls == []


async def test_load_active_memory_disabled_policy_has_no_reads() -> None:
    """Выключенная политика возвращает disabled без обращения к репозиторию и S3."""
    service, repository, content = _service(policy=_policy(enabled=False))

    active = await load_active_memory(service, 'u1')

    assert active.status is CoreMemoryStatus.DISABLED
    assert active.core is not None
    assert active.core.degradation_status is CoreMemoryStatus.DISABLED
    assert active.snapshot is None
    assert repository.get_state_calls == 0
    assert repository.get_revision_calls == 0
    assert content.read_calls == []


async def test_load_active_memory_paused_hides_content_before_read() -> None:
    """Пауза чтения до прохода не читает ревизию и S3."""
    service, repository, content = _service()
    await _seed_two_files(service)
    await service.set_controls(user_id='u1', read_paused=True)
    repository.reset_counts()
    content.read_calls.clear()

    active = await load_active_memory(service, 'u1')

    assert active.status is CoreMemoryStatus.READ_PAUSED
    assert active.snapshot is None
    assert active.core is not None
    assert active.core.text == ''
    assert active.core.active_revision == 2
    assert repository.get_state_calls == 1
    assert repository.get_revision_calls == 0
    assert content.read_calls == []


async def test_load_active_memory_rechecks_pause_after_reading_files() -> None:
    """Пауза, включённая во время чтения снимка, не отдаёт прочитанное содержимое."""
    service, repository, content = _service()
    await _seed_two_files(service)
    repository.reset_counts()
    content.read_calls.clear()

    async def _pause_on_read(_key: str) -> None:
        repository.states['u1'] = replace(repository.states['u1'], read_paused=True)

    content.read_hook = _pause_on_read

    active = await load_active_memory(service, 'u1')

    assert active.status is CoreMemoryStatus.READ_PAUSED
    assert active.snapshot is None
    assert active.core is not None
    assert active.core.text == ''
    assert active.core.active_revision == 2
    assert repository.get_revision_calls == 1
    assert repository.get_state_calls == 2
    assert len(content.read_calls) == 2


async def test_load_active_memory_core_storage_failure_is_unavailable() -> None:
    """Сбой чтения ядра даёт unavailable и не продолжает читать остальные файлы."""
    service, repository, content = _service()
    await _seed_two_files(service)
    repository.reset_counts()
    content.read_calls.clear()
    content.fail_read = RuntimeError('s3 down')

    active = await load_active_memory(service, 'u1')

    assert active.status is CoreMemoryStatus.UNAVAILABLE
    assert active.snapshot is None
    assert active.core is not None
    assert active.core.text == ''
    assert active.core.active_revision == 2
    assert repository.get_revision_calls == 1
    assert content.read_calls == [memory_object_key('u1', 2, 'MEMORY.md')]


async def test_load_active_memory_missing_other_file_degrades_with_core_preserved() -> None:
    """Пропавший не-ядровый файл — unavailable, уже прочитанное ядро сохраняется."""
    service, repository, content = _service()
    await _seed_two_files(service)
    repository.reset_counts()
    content.read_calls.clear()
    del content.objects[memory_object_key('u1', 2, 'notes/goals.md')]

    active = await load_active_memory(service, 'u1')

    assert active.status is CoreMemoryStatus.UNAVAILABLE
    assert active.snapshot is None
    assert active.core is not None
    assert active.core.text == 'core'
    assert repository.get_revision_calls == 1
    assert len(content.read_calls) == 2
