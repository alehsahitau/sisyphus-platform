"""Политика куратора пользовательских скиллов для application-слоя."""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ['SkillCuratorPolicy']


@dataclass(frozen=True, slots=True)
class SkillCuratorPolicy:
    """Флаги, расписание и лимиты курации скиллов."""

    enabled: bool = False
    user_skills_enabled: bool = True
    curator_enabled: bool = False
    schedule_days: int = 30
    scan_seconds: float = 3600.0
    lease_seconds: float = 1800.0
    max_sources: int = 5
    max_per_job: int = 5
    automode_max_applied_per_job: int = 1

    def __post_init__(self) -> None:
        """Отклонить неположительные интервалы и лимиты."""
        if self.schedule_days < 1:
            raise ValueError('skill_curator_schedule_days должен быть положительным')
        if self.scan_seconds <= 0 or self.lease_seconds <= 0:
            raise ValueError('интервалы куратора скиллов должны быть положительными')
        if self.max_sources < 1 or self.max_per_job < 1:
            raise ValueError('лимиты предложений скиллов должны быть положительными')
        if self.automode_max_applied_per_job < 0:
            raise ValueError('skill_automode_max_applied_per_job не может быть отрицательным')

    @property
    def active(self) -> bool:
        """Куратор активен только при мастер-флаге и включённых пользовательских скиллах."""
        return self.enabled and self.user_skills_enabled and self.curator_enabled
