"""Адаптер узкого hook `SkillCurationEnqueuePort` к сервису курации скиллов."""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.application.skill_curator.dto import SkillCurationRequestOutcome

if TYPE_CHECKING:
    from src.application.skill_curator.curation import SkillCurationService

__all__ = ['SkillCurationTriggerAdapter']

_SUCCESS_OUTCOMES = frozenset(
    {
        SkillCurationRequestOutcome.QUEUED.value,
        SkillCurationRequestOutcome.ALREADY_RUNNING.value,
    }
)


class SkillCurationTriggerAdapter:
    """Ставит задачу курации по срабатыванию триггера `skill_curation`."""

    def __init__(self, *, service: SkillCurationService | None) -> None:
        """Сохранить сервис; `None` — выключенный куратор (порт честно вернёт `None`)."""
        self._service = service

    async def enqueue(self, *, user_id: str, trigger_id: str) -> str | None:
        """Поставить ручную задачу курации с источником `cron_trigger`."""
        del trigger_id
        if self._service is None:
            return None
        result = await self._service.request_manual(user_id, trigger_source='cron_trigger')
        if result.outcome in _SUCCESS_OUTCOMES and result.job_id:
            return result.job_id
        return None
