"""Схема оформления профиля: валидация, владение и нормализация чтения."""

from __future__ import annotations

import pytest
from tests.support.storage import InMemoryUserRepository

from src.application.errors import InvalidCommandError
from src.application.identity.user_palette import SetPaletteUseCase, normalize_palette

_USER = 'usr_palette'
_ALLOWED = frozenset({'coral', 'graphite'})


def _users() -> InMemoryUserRepository:
    """Репозиторий с одним зарегистрированным пользователем."""
    users = InMemoryUserRepository()
    users.register_user(
        user_id=_USER,
        username='owner@example.test',
        password='secret-pass',  # noqa: S106 - тестовый пароль
    )
    return users


async def test_palette_is_saved_for_session_owner() -> None:
    """Владелец из сессии получает выбранную схему в профиле."""
    # Arrange
    users = _users()
    use_case = SetPaletteUseCase(users=users, allowed=_ALLOWED)

    # Act
    user = await use_case.execute(user_id=_USER, palette=' Graphite ')

    # Assert
    assert user.palette == 'graphite'
    stored = await users.get_by_id(_USER)
    assert stored is not None
    assert stored.palette == 'graphite'


async def test_unknown_palette_is_rejected_and_profile_is_unchanged() -> None:
    """Имя вне конфигурации не попадает в профиль."""
    # Arrange
    users = _users()
    use_case = SetPaletteUseCase(users=users, allowed=_ALLOWED)

    # Act / Assert
    with pytest.raises(InvalidCommandError, match='Схема оформления'):
        await use_case.execute(user_id=_USER, palette='neon')
    stored = await users.get_by_id(_USER)
    assert stored is not None
    assert stored.palette is None


async def test_empty_user_id_is_rejected() -> None:
    """Пустой владелец — ошибка вызова, а не запись в чужой профиль."""
    use_case = SetPaletteUseCase(users=_users(), allowed=_ALLOWED)

    with pytest.raises(ValueError, match='user_id'):
        await use_case.execute(user_id='   ', palette='coral')


async def test_unknown_user_is_rejected() -> None:
    """Отсутствующий профиль не создаётся побочно."""
    use_case = SetPaletteUseCase(users=_users(), allowed=_ALLOWED)

    with pytest.raises(ValueError, match='не найден'):
        await use_case.execute(user_id='usr_missing', palette='coral')


def test_normalize_returns_default_for_unknown_or_empty() -> None:
    """Чтение старой записи не оставляет интерфейс без схемы."""
    assert normalize_palette('graphite', allowed=_ALLOWED, default='coral') == 'graphite'
    assert normalize_palette('removed', allowed=_ALLOWED, default='coral') == 'coral'
    assert normalize_palette(None, allowed=_ALLOWED, default='coral') == 'coral'
