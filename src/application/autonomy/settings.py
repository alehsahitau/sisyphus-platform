"""Настройки режима автономии: owner-scoped чтение и смена выбора пользователя.

Режим — предпочтение пользователя, а не разрешение: при выключенной фиче
значение можно сохранить, но `feature_enabled=False` и гейт не вызывает
классификатор. Чужой `user_id` не читается: сервис работает только с
переданным проверенным principal владельцем.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.autonomy.dto import AutonomySettingsView, SetAutonomyModeCommand
from src.application.errors import InvalidCommandError
from src.domain.autonomy import AUTONOMY_MODES, AutonomyMode, parse_autonomy_mode

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.autonomy.ports import UserAutonomySettingsRepositoryPort

__all__ = [
    'GetAutonomySettingsQuery',
    'SetAutonomyModeUseCase',
    'UserAutonomySettingsService',
]

_log = logging.getLogger(__name__)


def _require_user_id(raw: str) -> str:
    """Вернуть непустой идентификатор владельца либо отклонить команду."""
    if not isinstance(raw, str) or not raw.strip():
        raise InvalidCommandError('Не указан пользователь для настроек автономии.', details={'reason': 'user_required'})
    return raw.strip()


class UserAutonomySettingsService:
    """Чтение и сохранение режима автономии владельца."""

    def __init__(
        self,
        *,
        repository: UserAutonomySettingsRepositoryPort,
        feature_enabled: bool = False,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сервис поверх owner-scoped репозитория."""
        self._repository = repository
        self._feature_enabled = feature_enabled
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def get(self, user_id: str) -> AutonomySettingsView:
        """Вернуть сохранённый режим владельца (по умолчанию `manual`)."""
        owner = _require_user_id(user_id)
        stored = await self._repository.get(owner)
        return self._view(stored or AutonomyMode.MANUAL)

    async def set_mode(self, command: SetAutonomyModeCommand) -> AutonomySettingsView:
        """Сохранить выбор режима; при выключенной фиче предпочтение сохраняется честно."""
        owner = _require_user_id(command.user_id)
        try:
            mode = parse_autonomy_mode(command.mode)
        except ValueError as exc:
            raise InvalidCommandError(
                'Неизвестный режим автономии.',
                details={'reason': 'invalid_autonomy_mode', 'mode': str(command.mode)},
            ) from exc
        await self._repository.set(owner, mode, self._clock())
        _log.info(
            'режим автономии сохранён',
            extra={'code': 'autonomy_mode_changed', 'user_id': owner, 'mode': mode.value},
        )
        return self._view(mode)

    def _view(self, mode: AutonomyMode) -> AutonomySettingsView:
        """Собрать view с фактической доступностью фичи и набором режимов."""
        return AutonomySettingsView(mode=mode, feature_enabled=self._feature_enabled, available_modes=AUTONOMY_MODES)


class GetAutonomySettingsQuery:
    """Запрос настроек автономии для UI-адаптера."""

    def __init__(self, *, service: UserAutonomySettingsService) -> None:
        """Сохранить сервис настроек."""
        self._service = service

    async def execute(self, *, user_id: str) -> AutonomySettingsView:
        """Прочитать настройки владельца; пустой `user_id` — `InvalidCommandError`."""
        return await self._service.get(user_id)


class SetAutonomyModeUseCase:
    """Смена режима автономии владельцем."""

    def __init__(self, *, service: UserAutonomySettingsService) -> None:
        """Сохранить сервис настроек."""
        self._service = service

    async def execute(self, command: SetAutonomyModeCommand) -> AutonomySettingsView:
        """Проверить режим и сохранить выбор владельца."""
        return await self._service.set_mode(command)
