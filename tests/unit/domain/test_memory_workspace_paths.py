"""Доменные правила путей и manifest файловой памяти."""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from src.domain.memory_workspace import (
    MemoryManifestEntry,
    MemoryPathError,
    build_manifest,
    is_core_memory_path,
    normalize_memory_path,
    parse_manifest,
)
from src.domain.user_storage import (
    inbox_object_key,
    memory_object_key,
    memory_revision_prefix,
    user_inbox_prefix,
    user_input_prefix,
    user_memory_prefix,
    user_object_prefix,
    user_skills_prefix,
    user_staging_job_prefix,
    user_staging_object_key,
    user_staging_prefix,
)


@pytest.mark.parametrize(
    ('raw', 'expected'),
    [
        ('MEMORY.md', 'MEMORY.md'),
        ('topics/notes.md', 'topics/notes.md'),
        ('work-2026/notes_1.md', 'work-2026/notes_1.md'),
        ('  notes/План.md  ', 'notes/План.md'),
    ],
)
def test_normalize_valid_paths(raw: str, expected: str) -> None:
    """Относительные POSIX `.md`-пути нормализуются и принимаются."""
    assert normalize_memory_path(raw) == expected
    assert is_core_memory_path(expected) is (expected == 'MEMORY.md')


@pytest.mark.parametrize(
    'raw',
    [
        '',
        '   ',
        '/abs.md',
        'dir/',
        'dir//file.md',
        'dir/../file.md',
        './file.md',
        'dir\\file.md',
        'file.txt',
        'file.MD',
        '.hidden.md',
        '.md',
        'dir/.hidden.md',
        'dir/file.md.',
        'dir/file name.md',
        'a' * 130 + '.md',
    ],
)
def test_invalid_paths_are_rejected(raw: str) -> None:
    """Абсолютные, пустые, `..`, обратные слэши и не-.md пути отклоняются."""
    with pytest.raises(MemoryPathError):
        normalize_memory_path(raw)


def test_non_string_path_is_rejected() -> None:
    """Нестрока на входе — ошибка пути, а не молчаливая конверсия."""
    bad: Any = None
    with pytest.raises(MemoryPathError):
        normalize_memory_path(bad)


def test_manifest_build_and_parse_roundtrip() -> None:
    """Manifest хранит только путь, UTF-8 размер и sha256 без текста."""
    files = {'topics/notes.md': 'Заметки', 'MEMORY.md': 'core'}

    manifest = build_manifest(files)
    parsed = parse_manifest(manifest)

    assert parsed == tuple(
        sorted(
            (
                MemoryManifestEntry(
                    path='MEMORY.md',
                    size_bytes=len(b'core'),
                    sha256=hashlib.sha256(b'core').hexdigest(),
                ),
                MemoryManifestEntry(
                    path='topics/notes.md',
                    size_bytes=len('Заметки'.encode()),
                    sha256=hashlib.sha256('Заметки'.encode()).hexdigest(),
                ),
            ),
            key=lambda item: item.path,
        )
    )
    assert 'Заметки' not in str(manifest)
    assert 'core' not in str(manifest)


def test_empty_and_broken_manifest() -> None:
    """Пустой manifest — пустой набор; повреждённый отклоняется."""
    assert parse_manifest({}) == ()
    assert parse_manifest({'files': []}) == ()
    with pytest.raises(ValueError, match='повреждён'):
        parse_manifest({'files': 'bad'})
    with pytest.raises(ValueError, match='памяти'):
        parse_manifest({'files': [{'path': '../escape.md', 'size_bytes': 1, 'sha256': 'x'}]})


def test_user_storage_key_layout() -> None:
    """Ключи пользователя единообразны: input/memory/inbox/skills/staging."""
    assert user_object_prefix('u1') == 'users/u1/'
    assert user_input_prefix('u1') == 'users/u1/input/'
    assert user_memory_prefix('u1') == 'users/u1/memory/'
    assert memory_revision_prefix('u1', 7) == 'users/u1/memory/rev_7/'
    assert memory_object_key('u1', 7, 'MEMORY.md') == 'users/u1/memory/rev_7/MEMORY.md'
    assert user_inbox_prefix('u1') == 'users/u1/inbox/'
    assert inbox_object_key('u1', 'abc') == 'users/u1/inbox/abc.md'
    assert user_skills_prefix('u1') == 'users/u1/skills/'
    assert user_staging_prefix('u1') == 'users/u1/staging/'
    assert user_staging_job_prefix('u1', 'job-1') == 'users/u1/staging/job-1/'
    assert user_staging_object_key('u1', 'job-1', 'MEMORY.md') == 'users/u1/staging/job-1/MEMORY.md'
    with pytest.raises(ValueError, match='user_id'):
        user_input_prefix('')
    with pytest.raises(ValueError, match='revision'):
        memory_revision_prefix('u1', 0)
