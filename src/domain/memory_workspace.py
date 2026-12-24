"""Доменные правила файловой памяти: пути, manifest и перечисления.

Контент памяти живёт в S3, поэтому домен валидирует только относительные
POSIX-пути `.md` и метаданные manifest (путь, размер, sha256) без текста.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Any

__all__ = [
    'CORE_MEMORY_FILENAME',
    'MAX_MEMORY_PATH_LENGTH',
    'MAX_MEMORY_SEGMENT_LENGTH',
    'CurationJobStatus',
    'CurationTrigger',
    'InboxStatus',
    'MemoryAuthor',
    'MemoryManifestEntry',
    'MemoryPathError',
    'build_manifest',
    'is_core_memory_path',
    'normalize_memory_path',
    'parse_manifest',
]

CORE_MEMORY_FILENAME = 'MEMORY.md'
MAX_MEMORY_PATH_LENGTH = 512
MAX_MEMORY_SEGMENT_LENGTH = 128
_MARKDOWN_SUFFIX = '.md'


class MemoryPathError(ValueError):
    """Путь файла памяти не проходит правила относительного POSIX `.md`."""


class MemoryAuthor(StrEnum):
    """Автор ревизии памяти."""

    USER = 'user'
    CURATOR = 'curator'
    SYSTEM = 'system'


class InboxStatus(StrEnum):
    """Статус inbox-предложения чат-агента."""

    PENDING = 'pending'
    PROCESSED = 'processed'
    DISCARDED = 'discarded'


class CurationTrigger(StrEnum):
    """Причина запуска задачи куратора."""

    SCHEDULE = 'schedule'
    MANUAL = 'manual'


class CurationJobStatus(StrEnum):
    """Состояние задачи куратора."""

    PENDING = 'pending'
    RUNNING = 'running'
    COMPLETED = 'completed'
    NO_CHANGES = 'no_changes'
    DISCARDED = 'discarded'
    FAILED = 'failed'


@dataclass(frozen=True, slots=True)
class MemoryManifestEntry:
    """Метаданные одного файла ревизии без содержимого."""

    path: str
    size_bytes: int
    sha256: str


def is_core_memory_path(path: str) -> bool:
    """Вернуть `True` для специального корневого файла `MEMORY.md`."""
    return path == CORE_MEMORY_FILENAME


def _validate_segment(segment: str) -> None:
    """Проверить один сегмент пути без нормализации регистра."""
    if not segment or len(segment) > MAX_MEMORY_SEGMENT_LENGTH:
        raise MemoryPathError('сегмент пути памяти пуст или слишком длинен')
    if segment in {'.', '..'} or segment.startswith('.') or segment.endswith('.'):
        raise MemoryPathError('недопустимый сегмент пути памяти')
    if not segment[0].isalnum():
        raise MemoryPathError('сегмент пути памяти должен начинаться с буквы или цифры')
    if any(not (char.isalnum() or char in '._-') for char in segment):
        raise MemoryPathError('сегмент пути памяти содержит недопустимые символы')


def normalize_memory_path(path: str) -> str:
    """Проверить и вернуть канонический относительный путь внутри `memory/`.

    Допустимы только `.md`-файлы, без абсолютных путей, `..`, обратных слэшей,
    пустых сегментов и скрытых имён. Пробелы по краям отбрасываются.
    """
    if not isinstance(path, str):
        raise MemoryPathError('путь файла памяти должен быть строкой')
    normalized = path.strip()
    if not normalized:
        raise MemoryPathError('путь файла памяти пуст')
    if len(normalized) > MAX_MEMORY_PATH_LENGTH:
        raise MemoryPathError('путь файла памяти слишком длинен')
    if '\\' in normalized or '\x00' in normalized:
        raise MemoryPathError('путь файла памяти содержит запрещённый символ')
    if normalized.startswith('/') or normalized.endswith('/'):
        raise MemoryPathError('путь файла памяти должен быть относительным')
    segments = normalized.split('/')
    if any(not segment for segment in segments):
        raise MemoryPathError('путь файла памяти содержит пустой сегмент')
    for segment in segments:
        _validate_segment(segment)
    if not segments[-1].endswith(_MARKDOWN_SUFFIX) or len(segments[-1]) <= len(_MARKDOWN_SUFFIX):
        raise MemoryPathError('файл памяти должен иметь расширение .md')
    return normalized


def build_manifest(files: Mapping[str, str]) -> dict[str, Any]:
    """Собрать JSONB-manifest ревизии: пути, UTF-8 размеры и sha256."""
    entries: list[dict[str, Any]] = []
    for path in sorted(files):
        normalized = normalize_memory_path(path)
        encoded = files[path].encode('utf-8')
        entries.append(
            {
                'path': normalized,
                'size_bytes': len(encoded),
                'sha256': hashlib.sha256(encoded).hexdigest(),
            }
        )
    return {'version': 1, 'files': entries}


def parse_manifest(manifest: Mapping[str, Any]) -> tuple[MemoryManifestEntry, ...]:
    """Разобрать manifest ревизии; пустой manifest — пустой набор файлов."""
    if not manifest:
        return ()
    raw_files = manifest.get('files', ())
    if not isinstance(raw_files, list):
        raise ValueError('manifest файлов памяти повреждён')
    entries: list[MemoryManifestEntry] = []
    for item in raw_files:
        if not isinstance(item, dict):
            raise ValueError('manifest файлов памяти повреждён')
        path = item.get('path')
        size_bytes = item.get('size_bytes')
        sha256 = item.get('sha256')
        if not isinstance(path, str) or not isinstance(size_bytes, int) or not isinstance(sha256, str):
            raise ValueError('manifest файлов памяти повреждён')
        if size_bytes < 0:
            raise ValueError('manifest файлов памяти повреждён')
        entries.append(MemoryManifestEntry(path=normalize_memory_path(path), size_bytes=size_bytes, sha256=sha256))
    return tuple(entries)
