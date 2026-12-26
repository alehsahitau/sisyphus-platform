"""Политика файловой памяти для application-слоя (без импорта конфига)."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

from src.application.errors import InvalidCommandError
from src.application.skill_curator.policy import SkillCuratorPolicy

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
    skill_curator_enabled: bool = False
    skill_curator_schedule_days: int = 30
    skill_curator_scan_seconds: float = 3600.0
    skill_curator_lease_seconds: float = 1800.0
    skill_proposal_max_sources: int = 5
    skill_proposal_max_per_job: int = 5
    skill_automode_max_applied_per_job: int = 1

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
        if self.skill_curator_schedule_days < 1 or self.skill_curator_scan_seconds <= 0:
            raise ValueError('расписание куратора скиллов должно быть положительным')
        if self.skill_curator_lease_seconds <= 0:
            raise ValueError('lease куратора скиллов должен быть положительным')
        if self.skill_proposal_max_sources < 1 or self.skill_proposal_max_per_job < 1:
            raise ValueError('лимиты предложений скиллов должны быть положительными')
        if self.skill_automode_max_applied_per_job < 0:
            raise ValueError('skill_automode_max_applied_per_job не может быть отрицательным')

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

    @property
    def skill_curator_active(self) -> bool:
        """Куратор скиллов активен при мастер-флаге и включённых пользовательских скиллах."""
        return self.skill_curator_policy.active

    @property
    def skill_curator_policy(self) -> SkillCuratorPolicy:
        """Собрать политику куратора скиллов из флагов файловой памяти."""
        return SkillCuratorPolicy(
            enabled=self.enabled,
            user_skills_enabled=self.user_skills_enabled,
            curator_enabled=self.skill_curator_enabled,
            schedule_days=self.skill_curator_schedule_days,
            scan_seconds=self.skill_curator_scan_seconds,
            lease_seconds=self.skill_curator_lease_seconds,
            max_sources=self.skill_proposal_max_sources,
            max_per_job=self.skill_proposal_max_per_job,
            automode_max_applied_per_job=self.skill_automode_max_applied_per_job,
        )
