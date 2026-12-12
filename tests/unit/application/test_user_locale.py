"""Unit-тесты смены языка интерфейса: владелец, допустимые значения, запись."""

from __future__ import annotations

import pytest
from tests.support.storage import InMemoryUserRepository

from src.application.errors import InvalidCommandError
from src.application.identity.user_locale import SetLocaleUseCase, normalize_locale
from src.domain.entities.models import DEFAULT_LOCALE

_PASSWORD = 'locale-pass'  # noqa: S105 - тестовый пароль


def _users_with(*user_ids: str) -> InMemoryUserRepository:
    users = InMemoryUserRepository()
    for user_id in user_ids:
        users.register_user(user_id=user_id, username=user_id, password=_PASSWORD)
    return users


async def test_locale_is_persisted_for_owner() -> None:
    """Успешная смена возвращает обновлённый профиль и сохраняет выбор."""
    users = _users_with('usr_a')
    use_case = SetLocaleUseCase(users=users)

    updated = await use_case.execute(user_id='usr_a', locale='en')

    assert updated.locale == 'en'
    stored = await users.get_by_id('usr_a')
    assert stored is not None
    assert stored.locale == 'en'


async def test_locale_change_does_not_touch_other_users() -> None:
    """Смена локали адресована владельцу: чужой профиль остаётся нетронутым."""
    users = _users_with('usr_a', 'usr_b')
    use_case = SetLocaleUseCase(users=users)

    await use_case.execute(user_id='usr_a', locale='en')

    other = await users.get_by_id('usr_b')
    assert other is not None
    assert other.locale == DEFAULT_LOCALE


async def test_unknown_locale_is_rejected_without_write() -> None:
    """Значение вне закрытого набора отклоняется, профиль не меняется."""
    users = _users_with('usr_a')
    use_case = SetLocaleUseCase(users=users)

    with pytest.raises(InvalidCommandError):
        await use_case.execute(user_id='usr_a', locale='de')

    stored = await users.get_by_id('usr_a')
    assert stored is not None
    assert stored.locale == DEFAULT_LOCALE


async def test_empty_owner_and_missing_user_are_rejected() -> None:
    """Пустой владелец и несуществующий `user_id` — ошибка, а не тихая запись."""
    use_case = SetLocaleUseCase(users=_users_with('usr_a'))

    with pytest.raises(ValueError, match='user_id'):
        await use_case.execute(user_id='  ', locale='en')
    with pytest.raises(ValueError, match='не найден'):
        await use_case.execute(user_id='usr_missing', locale='en')


def test_locale_value_is_normalized_for_reads() -> None:
    """Нормализация терпит регистр и пробелы, неизвестное сводит к RU."""
    assert normalize_locale(' EN ') == 'en'
    assert normalize_locale('ru') == 'ru'
    assert normalize_locale('de') == DEFAULT_LOCALE
    assert normalize_locale('') == DEFAULT_LOCALE


async def test_uppercase_locale_is_accepted_as_lowercase() -> None:
    """Ввод `EN` не ошибка пользователя: сравнение идёт по нижнему регистру."""
    users = _users_with('usr_a')

    updated = await SetLocaleUseCase(users=users).execute(user_id='usr_a', locale='EN')

    assert updated.locale == 'en'
