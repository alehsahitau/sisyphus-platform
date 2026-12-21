"""Тесты CLI provisioning пользователя через composition root."""

from __future__ import annotations

import argparse
import re
from typing import TYPE_CHECKING, Any, cast

import pytest

import src.bootstrap.entrypoints.create_user as create_user_entrypoint
from src.bootstrap.entrypoints.create_user import _create_user
from src.bootstrap.factories.persistence import provision_user
from src.domain.entities import User
from tests.support.storage import InMemoryUserRepository

if TYPE_CHECKING:
    from src.agent_core.persistence import PersistenceHandle
    from src.bootstrap.container import AppContainer


class _Handle:
    """Фейковый persistence handle."""

    def __init__(self, *, postgres: bool) -> None:
        self.is_postgres = postgres


class _Container:
    """Минимальный контейнер: фиксирует вызовы provisioning'а."""

    def __init__(self, *, postgres: bool = True) -> None:
        self._handle = _Handle(postgres=postgres)
        self.provision_calls: list[dict[str, str]] = []
        self.runtime_kwargs: dict[str, Any] = {}
        self.runtime_calls = 0
        self.closed = False

    async def aclose(self) -> None:
        """Зафиксировать закрытие контейнера."""
        self.closed = True

    async def ensure_runtime_ready(self, **kwargs: Any) -> _Handle:
        """Вернуть фейковый handle и запомнить флаги инициализации."""
        self.runtime_calls += 1
        self.runtime_kwargs = kwargs
        return self._handle

    async def provision_user(self, *, user_id: str, username: str, password: str, role: str) -> User:
        """Запомнить аргументы и вернуть доменного пользователя."""
        self.provision_calls.append(
            {
                'user_id': user_id,
                'username': username,
                'password': password,
                'role': role,
            }
        )
        return User(id=user_id, username=username.strip().lower(), role=role)


def _args(**overrides: str | None) -> argparse.Namespace:
    """Собрать аргументы CLI с дефолтами happy path."""
    values: dict[str, str | None] = {
        'username': 'alice',
        'password': 'secret',
        'user_id': 'usr_fixed',
        'role': 'user',
    }
    values.update(overrides)
    return argparse.Namespace(**values)


def _use_container(monkeypatch: pytest.MonkeyPatch, container: _Container) -> None:
    """Подменить bootstrap контейнера тестовым."""

    async def _bootstrap() -> _Container:
        return container

    monkeypatch.setattr(create_user_entrypoint, 'create_bootstrap_container', _bootstrap)


async def test_provisions_through_container(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI делегирует создание пользователя контейнеру и печатает результат."""
    container = _Container()
    _use_container(monkeypatch, container)

    await _create_user(_args())

    assert container.runtime_kwargs == {'check_llm_provider': False, 'run_startup_maintenance': False}
    assert container.provision_calls == [
        {'user_id': 'usr_fixed', 'username': 'alice', 'password': 'secret', 'role': 'user'}
    ]
    assert 'Создан/найден пользователь: usr_fixed (alice, роль user)' in capsys.readouterr().out


async def test_refuses_without_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    """In-memory provisioning не переживает процесс: CLI отказывает до создания."""
    container = _Container(postgres=False)
    _use_container(monkeypatch, container)

    with pytest.raises(SystemExit):
        await _create_user(_args())

    assert container.provision_calls == []


async def test_rejects_empty_password(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустой пароль завершает CLI до инициализации рантайма и обращения к контейнеру."""
    container = _Container()
    _use_container(monkeypatch, container)
    monkeypatch.setattr(create_user_entrypoint.getpass, 'getpass', lambda _prompt='': '')

    with pytest.raises(SystemExit):
        await _create_user(_args(password=None))

    assert container.runtime_calls == 0
    assert container.provision_calls == []


async def test_reads_password_from_prompt_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без `--password` пароль приходит из интерактивного ввода."""
    container = _Container()
    _use_container(monkeypatch, container)
    monkeypatch.setattr(create_user_entrypoint.getpass, 'getpass', lambda _prompt='': 'typed-pass')

    await _create_user(_args(password=None))

    assert container.provision_calls[0]['password'] == 'typed-pass'  # noqa: S105 - тестовый пароль


async def test_generates_user_id_when_omitted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустой `--user-id` заменяется сгенерированным `usr_<hex>`."""
    container = _Container()
    _use_container(monkeypatch, container)

    await _create_user(_args(user_id=''))

    (call,) = container.provision_calls
    assert re.fullmatch(r'usr_[0-9a-f]{12}', call['user_id'])


async def test_passes_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """Роль из `--role` доходит до provisioning'а без подмены."""
    container = _Container()
    _use_container(monkeypatch, container)

    await _create_user(_args(role='admin'))

    assert container.provision_calls[0]['role'] == 'admin'


class _InMemoryContainer:
    """Минимальный контейнер с реальным in-memory репозиторием пользователей."""

    def __init__(self) -> None:
        self.user_repo = InMemoryUserRepository()


class _InMemoryHandle:
    """Persistence handle без PostgreSQL: фабрика идёт в in-memory ветку."""

    is_postgres = False
    postgres_runtime = None


async def test_provision_user_in_memory_branch_is_idempotent() -> None:
    """Повтор provisioning'а с тем же логином возвращает существующего пользователя.

    In-memory ветка зеркалит `ON CONFLICT` Postgres-репозитория: второй вызов
    не создаёт нового пользователя, не перезаписывает маппинг логина и хеш пароля.
    """
    container = cast('AppContainer', _InMemoryContainer())
    handle = cast('PersistenceHandle', _InMemoryHandle())

    first = await provision_user(
        container,
        handle,
        user_id='usr_first',
        username='Alice',
        password='first-pass',  # noqa: S106 - тестовый пароль
        role='user',
    )
    second = await provision_user(
        container,
        handle,
        user_id='usr_second',
        username='alice',
        password='second-pass',  # noqa: S106 - тестовый пароль
        role='admin',
    )

    assert second.id == first.id == 'usr_first'
    assert await container.user_repo.verify_password(first.id, 'first-pass')
    assert not await container.user_repo.verify_password(first.id, 'second-pass')
