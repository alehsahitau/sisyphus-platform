"""MemoryWorkspaceService: ревизии, CAS, история, ядро, контролы и Forget All."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from tests.support.storage.memory_workspace_store import (
    InMemoryMemoryContent,
    InMemoryMemoryWorkspaceRepository,
)

from src.application.errors import (
    InvalidCommandError,
    MemoryEpochChangedError,
    NotFoundError,
    SourceUnavailableError,
    VersionConflictError,
)
from src.application.memory_workspace.dto import CoreMemoryStatus
from src.application.memory_workspace.policy import FileMemoryPolicy
from src.application.memory_workspace.service import MemoryWorkspaceService
from src.domain.user_storage import memory_object_key

_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)


class _Clock:
    """Управляемые часы сервиса."""

    def __init__(self, current: datetime = _NOW) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current


def _policy(
    *,
    enabled: bool = True,
    revision_history_limit: int = 20,
    revision_retention_days: int = 10,
    max_memory_file_bytes: int = 100,
    core_max_chars: int = 20,
    inbox_max_items: int = 2,
) -> FileMemoryPolicy:
    """Политика с включённой файловой памятью и малыми лимитами для тестов."""
    return FileMemoryPolicy(
        enabled=enabled,
        revision_history_limit=revision_history_limit,
        revision_retention_days=revision_retention_days,
        max_memory_file_bytes=max_memory_file_bytes,
        core_max_chars=core_max_chars,
        inbox_max_items=inbox_max_items,
    )


def _service(
    *,
    policy: FileMemoryPolicy | None = None,
    content: InMemoryMemoryContent | None = None,
    clock: _Clock | None = None,
) -> tuple[MemoryWorkspaceService, InMemoryMemoryWorkspaceRepository, InMemoryMemoryContent, _Clock]:
    """Собрать сервис на двойниках."""
    repository = InMemoryMemoryWorkspaceRepository()
    store = content or InMemoryMemoryContent()
    service_clock = clock or _Clock()
    service = MemoryWorkspaceService(
        repository=repository,
        content=store,
        policy=policy or _policy(),
        clock=service_clock,
    )
    return service, repository, store, service_clock


async def test_commit_prepared_revision_supports_curator_author_and_source_job() -> None:
    """Куратор активирует ревизию через сервис с author=curator и source_job_id."""
    service, repository, content, _clock = _service()
    job_id = uuid4()

    curated = await service.commit_prepared_revision(
        user_id='u1',
        files={'MEMORY.md': 'curated', 'topics/roles.md': 'roles'},
        expected_revision=None,
        author='curator',
        source_job_id=job_id,
        expected_epoch=0,
        event_type='revision.created',
        event_metadata={'operation': 'curation'},
    )

    assert curated.revision is not None
    info = await repository.get_revision(user_id='u1', revision_id=curated.revision)
    assert curated.author == 'curator'
    assert curated.files == {'MEMORY.md': 'curated', 'topics/roles.md': 'roles'}
    assert curated.memory_epoch == 0
    assert info is not None
    assert info.author == 'curator'
    assert info.source_job_id == job_id
    assert info.parent_revision is None
    assert repository.events[-1].event_type == 'revision.created'
    assert repository.events[-1].actor == 'curator'
    assert repository.events[-1].metadata['operation'] == 'curation'
    assert repository.events[-1].metadata['author'] == 'curator'
    assert repository.events[-1].metadata['source_job_id'] == str(job_id)
    assert memory_object_key('u1', curated.revision, 'MEMORY.md') in content.objects

    user_saved = await service.save_file(
        user_id='u1', path='notes.md', content='note', expected_revision=curated.revision
    )
    assert user_saved.revision is not None
    user_info = await repository.get_revision(user_id='u1', revision_id=user_saved.revision)
    assert user_saved.author == 'user'
    assert user_info is not None
    assert user_info.author == 'user'
    assert user_info.source_job_id is None
    assert repository.events[-1].actor == 'user'


async def test_commit_prepared_revision_rejects_stale_epoch_and_bad_author() -> None:
    """Кураторский commit уважает expected_epoch и валидирует автора до S3-записи."""
    service, _repository, content, _clock = _service()
    await service.save_file(user_id='u1', path='MEMORY.md', content='user', expected_revision=None)

    with pytest.raises(MemoryEpochChangedError):
        await service.commit_prepared_revision(
            user_id='u1',
            files={'MEMORY.md': 'curated'},
            expected_revision=1,
            author='curator',
            expected_epoch=1,
        )
    with pytest.raises(InvalidCommandError):
        await service.commit_prepared_revision(
            user_id='u1',
            files={'MEMORY.md': 'curated'},
            expected_revision=1,
            author='intruder',
            expected_epoch=0,
        )

    assert content.write_calls == [memory_object_key('u1', 1, 'MEMORY.md')]


async def test_save_file_creates_revision_and_reads_snapshot() -> None:
    """save_file пишет новую ревизию в S3 и активирует её в PG с manifest."""
    service, repository, content, _clock = _service()

    saved = await service.save_file(
        user_id='u1',
        path='topics/roles.md',
        content='Python',
        expected_revision=None,
    )
    snapshot = await service.get_snapshot(user_id='u1')

    assert saved.revision == 1
    assert saved.author == 'user'
    assert saved.memory_epoch == 0
    assert snapshot.files == {'topics/roles.md': 'Python'}
    assert snapshot.revision == 1
    assert snapshot.author == 'user'
    assert snapshot.created_at == _NOW
    assert content.objects == {memory_object_key('u1', 1, 'topics/roles.md'): 'Python'}
    revision = await repository.get_revision(user_id='u1', revision_id=1)
    assert revision is not None
    assert revision.parent_revision is None
    assert revision.files[0].path == 'topics/roles.md'
    assert revision.files[0].size_bytes == len(b'Python')
    assert repository.events[-1].event_type == 'revision.created'


async def test_delete_file_and_restore_revision() -> None:
    """Удаление создаёт ревизию без файла; restore копирует старые файлы в новую."""
    service, repository, content, _clock = _service()
    await service.save_file(user_id='u1', path='MEMORY.md', content='core', expected_revision=None)
    await service.save_file(user_id='u1', path='notes.md', content='note', expected_revision=1)

    deleted = await service.delete_file(user_id='u1', path='notes.md', expected_revision=2)
    restored = await service.restore_revision(user_id='u1', revision=2, expected_revision=3)
    history = await service.history(user_id='u1', limit=3)

    assert deleted.revision == 3
    assert deleted.files == {'MEMORY.md': 'core'}
    assert restored.revision == 4
    assert restored.files == {'MEMORY.md': 'core', 'notes.md': 'note'}
    assert [item.revision_id for item in history] == [4, 3, 2]
    assert repository.events[-1].event_type == 'revision.restored'
    assert content.objects[memory_object_key('u1', 4, 'notes.md')] == 'note'


async def test_stale_expected_revision_fails_before_s3_and_never_overwrites() -> None:
    """Несовпадение ожидаемой ревизии — VersionConflictError без записи в S3."""
    service, _repository, content, _clock = _service()
    await service.save_file(user_id='u1', path='MEMORY.md', content='first', expected_revision=None)

    with pytest.raises(VersionConflictError):
        await service.save_file(user_id='u1', path='MEMORY.md', content='second', expected_revision=None)

    assert content.write_calls == [memory_object_key('u1', 1, 'MEMORY.md')]
    snapshot = await service.get_snapshot(user_id='u1')
    assert snapshot.files == {'MEMORY.md': 'first'}


async def test_cas_conflict_after_s3_write_cleans_orphan_prefix() -> None:
    """Гонка на активации: второй писатель получает конфликт и чистит свой S3-префикс."""
    service, repository, content, _clock = _service()
    await service.save_file(user_id='u1', path='MEMORY.md', content='first', expected_revision=None)
    client_state = await service.get_state(user_id='u1')

    async def _racing_write(key: str, text: str) -> None:
        del key, text
        repository.states['u1'] = replace(repository.states['u1'], active_revision=999)

    content.write_hook = _racing_write
    with pytest.raises(VersionConflictError):
        await service.save_file(
            user_id='u1',
            path='MEMORY.md',
            content='second',
            expected_revision=client_state.active_revision,
        )

    assert memory_object_key('u1', 2, 'MEMORY.md') not in content.objects
    assert memory_object_key('u1', 1, 'MEMORY.md') in content.objects


async def test_epoch_conflict_after_s3_write_cleans_orphan_prefix() -> None:
    """Forget All во время записи побеждает: MemoryEpochChangedError и очистка orphan."""
    service, repository, content, _clock = _service()
    await service.save_file(user_id='u1', path='MEMORY.md', content='first', expected_revision=None)

    async def _racing_forget(key: str, text: str) -> None:
        del key, text
        content.write_hook = None
        await repository.forget_all(user_id='u1', actor='user', now=_NOW)

    content.write_hook = _racing_forget
    with pytest.raises(MemoryEpochChangedError):
        await service.save_file(user_id='u1', path='MEMORY.md', content='second', expected_revision=1)

    assert memory_object_key('u1', 2, 'MEMORY.md') not in content.objects
    state = await service.get_state(user_id='u1')
    assert state.active_revision is None
    assert state.memory_epoch == 1


async def test_s3_write_failure_leaves_state_and_history_untouched() -> None:
    """Сбой S3 до активации не создаёт ревизию и не оставляет partial-префикс."""
    service, repository, content, _clock = _service()
    content.fail_write = RuntimeError('s3 down')

    with pytest.raises(SourceUnavailableError):
        await service.save_file(user_id='u1', path='MEMORY.md', content='x', expected_revision=None)

    state = await service.get_state(user_id='u1')
    assert state.active_revision is None
    assert await repository.list_revisions(user_id='u1', limit=10) == []


async def test_validation_rejects_bad_paths_size_and_core_limit() -> None:
    """Пути, размер файла и лимит символов MEMORY.md проверяются до записи."""
    service, _repository, content, _clock = _service()
    with pytest.raises(InvalidCommandError):
        await service.save_file(user_id='u1', path='../escape.md', content='x', expected_revision=None)
    with pytest.raises(InvalidCommandError):
        await service.save_file(user_id='u1', path='notes.txt', content='x', expected_revision=None)
    with pytest.raises(InvalidCommandError):
        await service.save_file(user_id='u1', path='big.md', content='x' * 101, expected_revision=None)
    with pytest.raises(InvalidCommandError):
        await service.save_file(user_id='u1', path='MEMORY.md', content='x' * 21, expected_revision=None)
    with pytest.raises(NotFoundError):
        await service.delete_file(user_id='u1', path='missing.md', expected_revision=None)
    assert content.objects == {}


async def test_disabled_policy_rejects_mutations_and_degrades_core() -> None:
    """При `enabled=false` мутации отклоняются, get_core честно возвращает disabled."""
    service, _repository, content, _clock = _service(policy=_policy(enabled=False))

    with pytest.raises(InvalidCommandError):
        await service.save_file(user_id='u1', path='MEMORY.md', content='x', expected_revision=None)

    core = await service.get_core(user_id='u1')
    assert core.degradation_status is CoreMemoryStatus.DISABLED
    assert core.text == ''
    assert content.objects == {}


async def test_controls_pause_only_hides_core_and_never_blocks_user_edits() -> None:
    """update_paused не мешает пользователю; read_paused лишь скрывает ядро от runtime."""
    service, _repository, _content, _clock = _service()
    await service.save_file(user_id='u1', path='MEMORY.md', content='core', expected_revision=None)
    await service.save_file(user_id='u1', path='notes.md', content='note', expected_revision=1)

    paused = await service.set_controls(user_id='u1', read_paused=True, update_paused=True)
    assert paused.read_paused is True
    assert paused.update_paused is True

    core = await service.get_core(user_id='u1')
    assert core.degradation_status is CoreMemoryStatus.READ_PAUSED
    assert core.text == ''
    assert core.active_revision == 2

    saved = await service.save_file(user_id='u1', path='MEMORY.md', content='new', expected_revision=2)
    deleted = await service.delete_file(user_id='u1', path='notes.md', expected_revision=3)
    restored = await service.restore_revision(user_id='u1', revision=2, expected_revision=4)
    snapshot = await service.get_snapshot(user_id='u1')
    assert saved.revision == 3
    assert deleted.revision == 4
    assert restored.revision == 5
    assert snapshot.files == {'MEMORY.md': 'core', 'notes.md': 'note'}

    resumed = await service.set_controls(user_id='u1', read_paused=False)
    assert resumed.update_paused is True
    assert resumed.read_paused is False
    core_again = await service.get_core(user_id='u1')
    assert core_again.degradation_status is CoreMemoryStatus.OK
    assert core_again.text == 'core'

    forgotten = await service.forget_all(user_id='u1')
    assert forgotten.memory_epoch == 1
    assert (await service.get_state(user_id='u1')).active_revision is None


async def test_get_core_truncates_and_degrades_on_storage_failure() -> None:
    """Ядро обрезается по `core_max_chars`; ошибка/пропажа объекта — unavailable."""
    service, repository, content, clock = _service(policy=_policy(core_max_chars=20, max_memory_file_bytes=100))
    await service.save_file(user_id='u1', path='MEMORY.md', content='0123456789abcdef', expected_revision=None)
    narrowed = MemoryWorkspaceService(
        repository=repository,
        content=content,
        policy=_policy(core_max_chars=10, max_memory_file_bytes=100),
        clock=clock,
    )

    core = await narrowed.get_core(user_id='u1')
    assert core.degradation_status is CoreMemoryStatus.OK
    assert core.text == '0123456789'
    assert core.truncated is True

    content.fail_read = RuntimeError('s3 unavailable')
    failed = await narrowed.get_core(user_id='u1')
    assert failed.degradation_status is CoreMemoryStatus.UNAVAILABLE
    assert failed.text == ''


async def test_empty_state_snapshot_and_core_are_empty() -> None:
    """Пустое состояние отдаёт пустой снимок и пустое ядро без S3-записей."""
    service, _repository, _content, _clock = _service()

    snapshot = await service.get_snapshot(user_id='u1')
    core = await service.get_core(user_id='u1')

    assert snapshot.revision is None
    assert snapshot.files == {}
    assert snapshot.author is None
    assert core.active_revision is None
    assert core.text == ''
    assert core.degradation_status is CoreMemoryStatus.OK


async def test_save_file_applies_history_retention_and_keeps_active() -> None:
    """Успешная ревизия сама чистит старые метаданные/S3, активную не трогает."""
    clock = _Clock()
    service, repository, content, _clock = _service(
        clock=clock,
        policy=_policy(revision_history_limit=2, revision_retention_days=10),
    )
    for index in range(4):
        clock.current = _NOW + timedelta(days=index)
        await service.save_file(
            user_id='u1',
            path='MEMORY.md',
            content=f'v{index}',
            expected_revision=index if index > 0 else None,
        )

    remaining = [item.revision_id for item in await repository.list_revisions(user_id='u1', limit=10)]
    assert remaining == [4, 3]
    assert memory_object_key('u1', 1, 'MEMORY.md') not in content.objects
    assert memory_object_key('u1', 2, 'MEMORY.md') not in content.objects
    assert memory_object_key('u1', 4, 'MEMORY.md') in content.objects
    assert (await service.get_snapshot('u1')).revision == 4


async def test_save_file_removes_expired_revisions_even_when_within_history_limit() -> None:
    """Ревизии старше срока удаляются автоматически, кроме активной."""
    clock = _Clock(_NOW - timedelta(days=20))
    service, repository, _content, _clock = _service(
        clock=clock,
        policy=_policy(revision_history_limit=20, revision_retention_days=10),
    )
    await service.save_file(user_id='u1', path='MEMORY.md', content='old', expected_revision=None)
    clock.current = _NOW - timedelta(days=19)
    await service.save_file(user_id='u1', path='MEMORY.md', content='old2', expected_revision=1)
    clock.current = _NOW
    await service.save_file(user_id='u1', path='MEMORY.md', content='fresh', expected_revision=2)

    assert [item.revision_id for item in await repository.list_revisions(user_id='u1', limit=10)] == [3]


async def test_cleanup_history_failure_does_not_fail_save_file(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Сбой retention логируется WARNING и не отменяет уже активированную ревизию."""
    service, _repository, _content, _clock = _service()

    async def _broken(*_args: object, **_kwargs: object) -> int:
        raise RuntimeError('storage down')

    monkeypatch.setattr(service, 'cleanup_history', _broken)
    with caplog.at_level(logging.WARNING, logger='src.application.memory_workspace.service'):
        saved = await service.save_file(user_id='u1', path='MEMORY.md', content='core', expected_revision=None)

    assert saved.revision == 1
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert warnings
    assert warnings[-1].__dict__['error_type'] == 'RuntimeError'
    assert 'storage down' not in warnings[-1].getMessage()


async def test_forget_all_clears_memory_and_inbox_but_keeps_skills_and_input() -> None:
    """Forget All увеличивает epoch, чистит memory/inbox (PG+S3) и не трогает skills/input."""
    service, repository, content, _clock = _service()
    await service.save_file(user_id='u1', path='MEMORY.md', content='core', expected_revision=None)
    content.objects['users/u1/skills/my/SKILL.md'] = 'skill'
    content.objects['users/u1/input/doc1'] = 'bytes'
    content.objects['users/u1/staging/rev_99/MEMORY.md'] = 'staged'
    await repository.create_inbox_item(
        inbox_id=uuid4(),
        user_id='u1',
        object_key='users/u1/inbox/x.md',
        source_run_id='r1',
        max_items=5,
        now=_NOW,
    )
    content.objects['users/u1/inbox/x.md'] = 'note'

    result = await service.forget_all(user_id='u1')

    assert result.memory_epoch == 1
    assert result.revisions_removed == 1
    assert result.inbox_removed == 1
    assert result.content_cleaned is True
    state = await service.get_state(user_id='u1')
    assert state.active_revision is None
    assert state.memory_epoch == 1
    assert state.last_curated_at == _NOW
    assert state.last_curated_run_created_at == _NOW
    assert state.last_curated_run_id == ''
    assert await repository.list_revisions(user_id='u1', limit=10) == []
    assert content.objects == {'users/u1/skills/my/SKILL.md': 'skill', 'users/u1/input/doc1': 'bytes'}
    with pytest.raises(NotFoundError):
        await service.get_snapshot(user_id='u1', revision=1)

    again = await service.forget_all(user_id='u1')
    assert again.memory_epoch == 2
    assert again.revisions_removed == 0
    assert again.inbox_removed == 0


async def test_forget_all_reports_s3_failure_and_repeats_cleanup() -> None:
    """Сбой S3 не откатывает Forget All: metadata очищена, content_cleaned=False."""
    service, _repository, content, _clock = _service()
    await service.save_file(user_id='u1', path='MEMORY.md', content='core', expected_revision=None)
    content.fail_read = None
    original_delete_prefix = content.delete_prefix

    async def _failing_delete_prefix(prefix: str) -> int:
        del prefix
        raise RuntimeError('s3 down')

    content.delete_prefix = _failing_delete_prefix  # type: ignore[method-assign]

    result = await service.forget_all(user_id='u1')

    assert result.memory_epoch == 1
    assert result.content_cleaned is False
    assert memory_object_key('u1', 1, 'MEMORY.md') in content.objects

    content.delete_prefix = original_delete_prefix  # type: ignore[method-assign]
    repeated = await service.forget_all(user_id='u1')
    assert repeated.content_cleaned is True
    assert repeated.memory_epoch == 2
    assert content.objects == {}


async def test_get_snapshot_paths_reads_only_requested_file() -> None:
    """Фильтр `paths` читает из S3 только запрошенный файл ревизии."""
    service, _repository, content, _clock = _service()
    await service.save_file(user_id='u1', path='MEMORY.md', content='core', expected_revision=None)
    await service.save_file(user_id='u1', path='notes.md', content='note', expected_revision=1)
    content.read_calls.clear()

    snapshot = await service.get_snapshot('u1', paths=('notes.md',))

    assert snapshot.revision == 2
    assert snapshot.files == {'notes.md': 'note'}
    assert content.read_calls == [memory_object_key('u1', 2, 'notes.md')]


async def test_get_snapshot_missing_active_content_is_storage_error() -> None:
    """Потерянный объект активной ревизии — SourceUnavailableError, не пустой файл."""
    service, _repository, content, _clock = _service()
    await service.save_file(user_id='u1', path='MEMORY.md', content='core', expected_revision=None)
    del content.objects[memory_object_key('u1', 1, 'MEMORY.md')]

    with pytest.raises(SourceUnavailableError):
        await service.get_snapshot(user_id='u1')


async def test_get_snapshot_foreign_revision_is_not_found() -> None:
    """Чужая или неизвестная ревизия — NotFoundError."""
    service, _repository, _content, _clock = _service()
    await service.save_file(user_id='u1', path='MEMORY.md', content='core', expected_revision=None)

    with pytest.raises(NotFoundError):
        await service.get_snapshot(user_id='u2', revision=1)
    with pytest.raises(NotFoundError):
        await service.get_snapshot(user_id='u1', revision=999)
