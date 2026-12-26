"""Конфигурация файловой памяти (`FILE_MEMORY_*`, TOML-файла нет).

Все значения — дефолты класса; отдельный `config/file_memory.toml` не создаётся,
иначе он заморозил бы дефолты. `enabled=False` — мастер-флаг выключен, при этом
`curator_enabled`/`user_skills_enabled`/`product_memory_enabled` остаются
декларациями и не считаются ошибкой: эффективные `*_active` ложны.
"""

from __future__ import annotations

from typing import ClassVar

from pydantic import Field

from src.application.memory_workspace.policy import FileMemoryPolicy
from src.infrastructure.config.app_config import BaseAppConfig

__all__ = ['FileMemoryConfig']


class FileMemoryConfig(BaseAppConfig):
    """Флаги, лимиты и расписание файловой памяти, skills и куратора."""

    model_config = BaseAppConfig.build_config(env_prefix='FILE_MEMORY_')
    config_files: ClassVar[tuple[str, ...]] = ()

    enabled: bool = False
    curator_enabled: bool = True
    curator_schedule_days: int = Field(default=30, ge=1)
    curator_scan_seconds: float = Field(default=3600.0, gt=0)
    curator_lease_seconds: float = Field(default=1800.0, gt=0)
    curator_batch_runs: int = Field(default=20, ge=1)
    curator_max_input_chars: int = Field(default=60000, gt=0)
    revision_history_limit: int = Field(default=20, ge=1)
    revision_retention_days: int = Field(default=90, ge=1)
    max_memory_file_bytes: int = Field(default=32768, gt=0)
    core_max_chars: int = Field(default=4000, gt=0)
    inbox_max_items: int = Field(default=50, ge=1)
    user_skills_enabled: bool = True
    product_memory_enabled: bool = True
    skill_curator_enabled: bool = False
    skill_curator_schedule_days: int = Field(default=30, ge=1)
    skill_curator_scan_seconds: float = Field(default=3600.0, gt=0)
    skill_curator_lease_seconds: float = Field(default=1800.0, gt=0)
    skill_proposal_max_sources: int = Field(default=5, ge=1, le=10)
    skill_proposal_max_per_job: int = Field(default=5, ge=1, le=5)
    skill_automode_max_applied_per_job: int = Field(default=1, ge=0, le=5)

    def check_invariants(self) -> None:
        """Проверить положительность лимитов; выключенный мастер-флаг не ошибка."""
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
        """Куратор активен только при включённом мастер-флаге."""
        return self.enabled and self.curator_enabled

    @property
    def user_skills_active(self) -> bool:
        """Пользовательские skills активны только при включённом мастер-флаге."""
        return self.enabled and self.user_skills_enabled

    @property
    def product_memory_active(self) -> bool:
        """Product-память активна только при включённом мастер-флаге."""
        return self.enabled and self.product_memory_enabled

    @property
    def skill_curator_active(self) -> bool:
        """Куратор скиллов активен при мастер-флаге и включённых пользовательских скиллах."""
        return self.enabled and self.user_skills_enabled and self.skill_curator_enabled

    def to_policy(self) -> FileMemoryPolicy:
        """Собрать application-политику из конфига."""
        return FileMemoryPolicy(
            enabled=self.enabled,
            curator_enabled=self.curator_enabled,
            curator_schedule_days=self.curator_schedule_days,
            curator_scan_seconds=self.curator_scan_seconds,
            curator_lease_seconds=self.curator_lease_seconds,
            curator_batch_runs=self.curator_batch_runs,
            curator_max_input_chars=self.curator_max_input_chars,
            revision_history_limit=self.revision_history_limit,
            revision_retention_days=self.revision_retention_days,
            max_memory_file_bytes=self.max_memory_file_bytes,
            core_max_chars=self.core_max_chars,
            inbox_max_items=self.inbox_max_items,
            user_skills_enabled=self.user_skills_enabled,
            product_memory_enabled=self.product_memory_enabled,
            skill_curator_enabled=self.skill_curator_enabled,
            skill_curator_schedule_days=self.skill_curator_schedule_days,
            skill_curator_scan_seconds=self.skill_curator_scan_seconds,
            skill_curator_lease_seconds=self.skill_curator_lease_seconds,
            skill_proposal_max_sources=self.skill_proposal_max_sources,
            skill_proposal_max_per_job=self.skill_proposal_max_per_job,
            skill_automode_max_applied_per_job=self.skill_automode_max_applied_per_job,
        )
