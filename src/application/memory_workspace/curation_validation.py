"""Детерминированная проверка решения куратора перед записью ревизии.

Модель не является границей доверия: пути, размеры, ядро `MEMORY.md`, служебные
области и секреты проверяются по полному итоговому снимку, а не только по
изменённым файлам.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from src.domain.memory_workspace import MemoryPathError, is_core_memory_path, normalize_memory_path

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.application.memory_workspace.dto import CuratorDecision, CuratorOperation

__all__ = ['CurationValidationError', 'apply_curator_decision']

_RESERVED_ROOTS = frozenset({'skills', 'product', 'input', 'inbox', 'staging'})

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'\bsk-(?:proj-|live-|test-|ant-)?[A-Za-z0-9_-]{16,}\b'),
    re.compile(r'\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b'),
    re.compile(r'\bAKIA[0-9A-Z]{16}\b'),
    re.compile(r'\bAIza[0-9A-Za-z_-]{30,}\b'),
    re.compile(r'-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----'),
    re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}'),
    re.compile(r'\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}'),
)
_SECRET_ASSIGNMENT = re.compile(
    r'(?i)\b(?:password|passwd|pwd|api[_-]?key|access[_-]?token|secret[_-]?key|token|токен|пароль)'
    r'\s*[:=]\s*["\']?(?P<value>[^\s"\'<>]{6,})'
)
_SECRET_PLACEHOLDERS = frozenset(
    {
        'example',
        'examples',
        'placeholder',
        'redacted',
        'changeme',
        'change-me',
        'password',
        'passwd',
        'secret',
        'token',
        '...',
        '***',
        '****',
        'xxxx',
        'xxxxx',
    }
)
_SECRET_PLACEHOLDER_PREFIXES = ('<', '$', '{', '[', '%')


class CurationValidationError(Exception):
    """Нарушение контракта решения куратора с безопасным машинным кодом."""

    def __init__(self, code: str) -> None:
        """Сохранить код причины без содержимого файлов."""
        super().__init__(code)
        self.code = code


def _contains_secret(text: str) -> bool:
    """Найти типичные токены, приватные ключи и явные присваивания секретов."""
    if any(pattern.search(text) for pattern in _SECRET_PATTERNS):
        return True
    for match in _SECRET_ASSIGNMENT.finditer(text):
        value = match.group('value').casefold().strip('.,;:!?)]}>')
        if value.startswith(_SECRET_PLACEHOLDER_PREFIXES) or value in _SECRET_PLACEHOLDERS:
            continue
        return True
    return False


def _reserved_root(path: str) -> bool:
    """Запретить служебные и чужие области в пути файла памяти."""
    return path.split('/', 1)[0].casefold() in _RESERVED_ROOTS


def _validated_path(operation: CuratorOperation) -> str:
    """Проверить действие и путь операции куратора."""
    if operation.action not in {'write', 'delete'}:
        raise CurationValidationError('invalid_operation')
    if not isinstance(operation.path, str):
        raise CurationValidationError('invalid_path')
    try:
        path = normalize_memory_path(operation.path)
    except MemoryPathError as exc:
        raise CurationValidationError('invalid_path') from exc
    if _reserved_root(path):
        raise CurationValidationError('reserved_path')
    return path


def _validated_content(path: str, content: object, *, max_memory_file_bytes: int, core_max_chars: int) -> str:
    """Проверить содержимое записи: тип, размеры, ядро и отсутствие секретов."""
    if not isinstance(content, str) or '\x00' in content:
        raise CurationValidationError('invalid_content')
    if len(content.encode('utf-8')) > max_memory_file_bytes:
        raise CurationValidationError('file_too_large')
    if is_core_memory_path(path) and len(content) > core_max_chars:
        raise CurationValidationError('core_too_large')
    if _contains_secret(content):
        raise CurationValidationError('secret_detected')
    return content


def _validate_final_files(
    files: Mapping[str, str],
    *,
    max_memory_file_bytes: int,
    core_max_chars: int,
) -> None:
    """Проверить весь итоговый снимок, а не только изменённые файлы."""
    for path, content in files.items():
        try:
            normalized = normalize_memory_path(path)
        except MemoryPathError as exc:
            raise CurationValidationError('invalid_path') from exc
        if _reserved_root(normalized):
            raise CurationValidationError('reserved_path')
        _validated_content(
            normalized,
            content,
            max_memory_file_bytes=max_memory_file_bytes,
            core_max_chars=core_max_chars,
        )


def apply_curator_decision(
    base_files: Mapping[str, str],
    decision: CuratorDecision,
    *,
    max_memory_file_bytes: int,
    core_max_chars: int,
) -> dict[str, str] | None:
    """Применить операции к снимку и проверить итоговый набор файлов.

    Возвращает новый снимок либо `None`, если решение `no_changes` или не дало
    фактического изменения. Нарушение контракта — `CurationValidationError`.
    """
    if decision.action == 'no_changes':
        if decision.operations:
            raise CurationValidationError('invalid_decision')
        return None
    if decision.action != 'update' or not decision.operations:
        raise CurationValidationError('invalid_decision')
    files = dict(base_files)
    for operation in decision.operations:
        path = _validated_path(operation)
        if operation.action == 'write':
            files[path] = _validated_content(
                path,
                operation.content,
                max_memory_file_bytes=max_memory_file_bytes,
                core_max_chars=core_max_chars,
            )
        else:
            files.pop(path, None)
    _validate_final_files(
        files,
        max_memory_file_bytes=max_memory_file_bytes,
        core_max_chars=core_max_chars,
    )
    if files == dict(base_files):
        return None
    return files
