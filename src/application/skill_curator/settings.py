"""Настройки пользователя для куратора скиллов и auto-mode."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError
from src.application.memory_workspace.policy import require_memory_user
from src.application.skill_curator.dto import UserSkillSettings
from src.domain.skill_proposal import (
    AUTOMODE_SCOPES,
    SKILL_AUTOMODE_MAX_CONFIDENCE,
    SKILL_AUTOMODE_MIN_CONFIDENCE,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.skill_curator.dto import SkillCuratorState
    from src.application.skill_curator.ports import SkillCuratorRepositoryPort

__all__ = ['UserSkillSettingsService']


def _settings_from_state(state: SkillCuratorState | None, *, user_id: str) -> UserSkillSettings:
    """Спроецировать control-plane состояние в настройки пользователя."""
    if state is None:
        return UserSkillSettings(user_id=user_id)
    return UserSkillSettings(
        user_id=state.user_id,
        automode_enabled=state.automode_enabled,
        automode_scope=state.automode_scope,
        automode_min_confidence=state.automode_min_confidence,
        curation_paused=state.update_paused,
        last_curated_at=state.last_curated_at,
        updated_at=state.updated_at,
    )


class UserSkillSettingsService:
    """Чтение и изменение настроек курации/auto-mode владельцем."""

    def __init__(
        self,
        *,
        repository: SkillCuratorRepositoryPort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сервис на порту состояния."""
        self._repository = repository
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def get(self, user_id: str) -> UserSkillSettings:
        """Вернуть настройки владельца; отсутствие строки — дефолты."""
        actor = require_memory_user(user_id)
        state = await self._repository.get_state(user_id=actor)
        return _settings_from_state(state, user_id=actor)

    async def update(
        self,
        user_id: str,
        *,
        automode_enabled: bool | None = None,
        automode_scope: str | None = None,
        automode_min_confidence: float | None = None,
        curation_paused: bool | None = None,
    ) -> UserSkillSettings:
        """Обновить переданные настройки и вернуть каноническое состояние."""
        actor = require_memory_user(user_id)
        if automode_enabled is not None and not isinstance(automode_enabled, bool):
            raise InvalidCommandError('Флаг auto-mode должен быть логическим.')
        if curation_paused is not None and not isinstance(curation_paused, bool):
            raise InvalidCommandError('Флаг паузы курации должен быть логическим.')
        if automode_scope is not None and automode_scope not in AUTOMODE_SCOPES:
            raise InvalidCommandError('Неизвестная область auto-mode.')
        confidence = self._validated_confidence(automode_min_confidence)
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=UTC)
        state = await self._repository.update_settings(
            user_id=actor,
            automode_enabled=automode_enabled,
            automode_scope=automode_scope,
            automode_min_confidence=confidence,
            curation_paused=curation_paused,
            now=now,
        )
        return _settings_from_state(state, user_id=actor)

    @staticmethod
    def _validated_confidence(value: float | None) -> float | None:
        """Проверить порог уверенности auto-mode: конечное число 0.5..0.99."""
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise InvalidCommandError('Порог уверенности auto-mode должен быть числом.')
        numeric = float(value)
        if not math.isfinite(numeric) or not (
            SKILL_AUTOMODE_MIN_CONFIDENCE <= numeric <= SKILL_AUTOMODE_MAX_CONFIDENCE
        ):
            raise InvalidCommandError('Порог уверенности auto-mode должен быть от 0.5 до 0.99.')
        return numeric
