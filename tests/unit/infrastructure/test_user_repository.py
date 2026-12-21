"""Тесты адаптеров учётных записей: отсутствие учётных данных по умолчанию."""

from __future__ import annotations

from tests.support.storage import InMemoryUserRepository, LocalPasswordAuthService


async def test_user_repository_has_no_default_credentials() -> None:
    """Пустой репозиторий не содержит предустановленного `admin/admin`."""
    repo = InMemoryUserRepository()
    auth = LocalPasswordAuthService(repo)

    assert await repo.get_by_username('admin') is None
    assert await auth.authenticate('admin', 'admin') is None


async def test_explicit_registration_authenticates() -> None:
    """Явно зарегистрированный пользователь проходит аутентификацию."""
    repo = InMemoryUserRepository()
    user = repo.register_user(user_id='usr_dev', username='dev', password='local-dev-pass')  # noqa: S106 - тестовый пароль
    auth = LocalPasswordAuthService(repo)

    session = await auth.authenticate('dev', 'local-dev-pass')

    assert session is not None
    assert session.user_id == user.id
    assert await auth.authenticate('dev', 'wrong') is None
