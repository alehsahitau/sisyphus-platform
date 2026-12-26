"""Детерминированная проверка решения куратора перед записью ревизии.

Модель не является границей доверия: пути, размеры, ядро `MEMORY.md`, служебные
области и секреты проверяются по полному итоговому снимку, а не только по
изменённым файлам.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.domain.memory_workspace import MemoryPathError, is_core_memory_path, normalize_memory_path
from src.domain.security import Verdict, contains_secret, scan_text

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.application.memory_workspace.dto import CuratorDecision, CuratorOperation

__all__ = ['CurationValidationError', 'apply_curator_decision']

_RESERVED_ROOTS = frozenset({'skills', 'product', 'input', 'inbox', 'staging'})


class CurationValidationError(Exception):
    """Нарушение контракта решения куратора с безопасным машинным кодом."""

    def __init__(
        self,
        code: str,
        *,
        rule_ids: tuple[str, ...] = (),
        score: float = 0.0,
        verdict: str = '',
    ) -> None:
        """Сохранить код причины и обезличенные метаданные без содержимого файлов."""
        super().__init__(code)
        self.code = code
        self.rule_ids = rule_ids
        self.score = score
        self.verdict = verdict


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
    if contains_secret(content):
        raise CurationValidationError('secret_detected')
    return content


def _validated_injection(content: str) -> None:
    """Отклонить итоговый файл с инъекцией; исходный текст в ошибку не попадает."""
    result = scan_text(content)
    if result.verdict is Verdict.ALLOW:
        return
    code = 'injection_blocked' if result.verdict is Verdict.BLOCK else 'injection_quarantined'
    raise CurationValidationError(
        code,
        rule_ids=result.rule_ids,
        score=result.score,
        verdict=result.verdict.value,
    )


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
        _validated_injection(content)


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
