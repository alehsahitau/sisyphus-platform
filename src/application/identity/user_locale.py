"""Смена языка интерфейса аккаунта.

`locale` — свойство профиля, а не сессии: выбор переживает устройства и
перезагрузку. Сценарий не решает, кто владелец: `user_id` приходит из
проверенной сессии, а значение сверяется с закрытым набором `USER_LOCALES`,
чтобы мусор из клиента не попал в БД и не сломал каталог подписей.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError
from src.domain.entities.models import DEFAULT_LOCALE, USER_LOCALES

if TYPE_CHECKING:
    from src.application.identity.ports import UserLocalePort
    from src.domain.entities import User

__all__ = ['DEFAULT_LOCALE', 'SUPPORTED_LOCALES', 'SetLocaleUseCase', 'normalize_locale']

#: Закрытый набор языков интерфейса для потребителей вне домена: UI видит
#: application-контракты, а не сущности, поэтому набор отдаётся здесь.
SUPPORTED_LOCALES: frozenset[str] = USER_LOCALES

_log = logging.getLogger(__name__)


def normalize_locale(value: str) -> str:
    """Привести значение к допустимой локали; неизвестное — RU по умолчанию.

    Для чтения (аноним, битая запись) нужен безопасный дефолт, поэтому функция
    не бросает: отказ валидации — задача `SetLocaleUseCase`.
    """
    normalized = value.strip().lower()
    return normalized if normalized in USER_LOCALES else DEFAULT_LOCALE


class SetLocaleUseCase:
    """Сохранить выбранный язык интерфейса для владельца сессии."""

    def __init__(self, *, users: UserLocalePort) -> None:
        """Собрать сценарий.

        Args:
            users: Порт записи локали в профиль пользователя.
        """
        self._users = users

    async def execute(self, *, user_id: str, locale: str) -> User:
        """Записать локаль и вернуть обновлённый профиль.

        Args:
            user_id: Владелец из проверенной сессии (не из payload клиента).
            locale: Желаемый язык интерфейса.

        Returns:
            Пользователь с сохранённой локалью.

        Raises:
            ValueError: `user_id` пуст или пользователь не найден.
            InvalidCommandError: Значение локали вне `USER_LOCALES`.
        """
        owner = user_id.strip()
        if not owner:
            raise ValueError('user_id не может быть пустым')
        normalized = locale.strip().lower()
        if normalized not in USER_LOCALES:
            raise InvalidCommandError(f'Язык интерфейса должен быть одним из {sorted(USER_LOCALES)}.')
        user = await self._users.set_locale(user_id=owner, locale=normalized)
        _log.info('язык интерфейса изменён', extra={'user_id': owner, 'locale': normalized})
        return user
