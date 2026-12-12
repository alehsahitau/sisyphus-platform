"""Выключение аккаунта без потери данных.

`disabled_at` — account-состояние, а не удаление: история остаётся, но вход
и `SessionAuthService.resolve` отклоняют пользователя, а все сессии отзываются в
той же транзакции, что и запись флага. Идемпотентность важна: повторный запуск
CLI не должен менять исходное время выключения.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.identity.ports import UserRegistrationPort

__all__ = ['DisableUserUseCase']

_log = logging.getLogger(__name__)


class DisableUserUseCase:
    """Выключить учётную запись и отозвать её сессии."""

    def __init__(
        self,
        *,
        users: UserRegistrationPort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            users: Порт, который атомарно пишет `disabled_at` и отзывает сессии.
            clock: Источник времени (для детерминированных тестов).
        """
        self._users = users
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(self, user_id: str) -> None:
        """Выключить пользователя; повторный вызов не меняет первый `disabled_at`."""
        normalized = user_id.strip()
        if not normalized:
            raise ValueError('user_id не может быть пустым')
        await self._users.disable_user(user_id=normalized, now=self._clock())
        _log.info('аккаунт выключен, сессии отозваны', extra={'user_id': normalized})
