"""Политика файловой памяти для application-слоя (без импорта конфига)."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

from src.application.errors import InvalidCommandError

__all__ = ['FileMemoryPolicy', 'require_memory_user']


def require_memory_user(user_id: str) -> str:
    """Проверить непустой безопасный идентификатор владельца памяти.

    Идентификатор входит в S3-ключ `users/<id>/...`, поэтому пустой, с
    пробелами по краям, `..`, разделителями и управляющими символами
    отклоняется до любого чтения/записи.
    """
    if not isinstance(user_id, str) or not user_id or user_id != user_id.strip():
        raise InvalidCommandError('Некорректный идентификатор пользователя.')
    if any(ch in user_id for ch in ('/', '\\', '\x00')) or user_id in {'.', '..'}:
        raise InvalidCommandError('Некорректный идентификатор пользователя.')
    if any(unicodedata.category(ch).startswith('C') for ch in user_id):
        raise InvalidCommandError('Некорректный идентификатор пользователя.')
    return user_id


@dataclass(frozen=True, slots=True)
class FileMemoryPolicy:
    """Флаги и лимиты новой файловой памяти, skills и куратора."""

    enabled: bool = False
    curator_enabled: bool = True
    curator_schedule_days: int = 30
    curator_scan_seconds: float = 3600.0
    curator_lease_seconds: float = 1800.0
    curator_batch_runs: int = 20
    curator_max_input_chars: int = 60000
    revision_history_limit: int = 20
    revision_retention_days: int = 90
    max_memory_file_bytes: int = 32768
    core_max_chars: int = 4000
    inbox_max_items: int = 50
    user_skills_enabled: bool = True
    product_memory_enabled: bool = True

    def __post_init__(self) -> None:
        """Отклонить неположительные лимиты, даже если политика собрана вручную."""
        if self.curator_schedule_days < 1:
            raise ValueError('curator_schedule_days должен быть положительным')
        if self.curator_scan_seconds <= 0 or self.curator_lease_seconds <= 0:
            raise ValueError('интервалы куратора должны быть положительными')
        if self.curator_batch_runs < 1 or self.curator_max_input_chars <= 0:
            raise ValueError('батч и лимит входа куратора должны быть положительными')
        if self.revision_history_limit < 1 or self.revision_retention_days < 1:
            raise ValueError('лимиты истории ревизий должны быть положительными')
        if self.max_memory_file_bytes <= 0 or self.core_max_chars <= 0 or self.inbox_max_items < 1:
            raise ValueError('лимиты памяти и inbox должны быть положительными')

    @property
    def memory_active(self) -> bool:
        """Мастер-флаг включён."""
        return self.enabled

    @property
    def curator_active(self) -> bool:
        """Куратор активен только при включённой файловой памяти."""
        return self.enabled and self.curator_enabled

    @property
    def user_skills_active(self) -> bool:
        """Пользовательские skills активны только при включённой файловой памяти."""
        return self.enabled and self.user_skills_enabled

    @property
    def product_memory_active(self) -> bool:
        """Общая product-память активна только при включённой файловой памяти."""
        return self.enabled and self.product_memory_enabled
