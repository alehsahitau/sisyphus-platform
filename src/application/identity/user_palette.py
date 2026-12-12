"""Смена схемы оформления аккаунта.

Схема — предпочтение профиля, а не сессии: выбор переживает устройства и
перезагрузку. Набор допустимых имён приходит из конфигурации UI
(`[palettes.<имя>]`), поэтому сценарий не знает конкретных палитр и не
дублирует список: новый набор подключается конфигом, а не правкой кода.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError

if TYPE_CHECKING:
    from src.application.identity.ports import UserPalettePort
    from src.domain.entities import User

__all__ = ['SetPaletteUseCase', 'normalize_palette']

_log = logging.getLogger(__name__)


def normalize_palette(value: str | None, *, allowed: frozenset[str], default: str) -> str:
    """Привести значение к известной схеме; неизвестное — схема поставки.

    Для чтения (старая запись, удалённая из конфига палитра) нужен безопасный
    дефолт, поэтому функция не бросает: отказ валидации — задача
    `SetPaletteUseCase`.
    """
    candidate = (value or '').strip().lower()
    return candidate if candidate in allowed else default


class SetPaletteUseCase:
    """Сохранить выбранную схему оформления для владельца сессии."""

    def __init__(self, *, users: UserPalettePort, allowed: frozenset[str]) -> None:
        """Собрать сценарий.

        Args:
            users: Порт записи схемы в профиль пользователя.
            allowed: Закрытый набор имён схем из конфигурации UI.
        """
        self._users = users
        self._allowed = allowed

    async def execute(self, *, user_id: str, palette: str) -> User:
        """Записать схему и вернуть обновлённый профиль.

        Args:
            user_id: Владелец из проверенной сессии (не из payload клиента).
            palette: Имя схемы оформления.

        Returns:
            Пользователь с сохранённой схемой.

        Raises:
            ValueError: `user_id` пуст или пользователь не найден.
            InvalidCommandError: Имя схемы вне набора конфигурации.
        """
        owner = user_id.strip()
        if not owner:
            raise ValueError('user_id не может быть пустым')
        candidate = palette.strip().lower()
        if candidate not in self._allowed:
            raise InvalidCommandError(
                f'Схема оформления должна быть одной из {sorted(self._allowed)}.',
                details={'palette': candidate},
            )
        user = await self._users.set_palette(user_id=owner, palette=candidate)
        _log.info('схема оформления изменена', extra={'user_id': owner, 'palette': candidate})
        return user
