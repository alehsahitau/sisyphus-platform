"""Bootstrap-пользователь: production-запрет admin и INFO-события без пароля."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from src.bootstrap.factories.persistence import ensure_bootstrap_user
from src.domain.entities import User
from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.config.runtime_env import RuntimeEnvConfig
from src.infrastructure.config.secrets import APPLICATION_KEY_ENV, encrypt_value

if TYPE_CHECKING:
    from collections.abc import Iterator

    from src.agent_core.persistence import PersistenceHandle
    from src.bootstrap.container import AppContainer

_PASSWORD = 'super-secret-password'  # noqa: S105 - тестовый пароль, не секрет
_LOGGER = 'src.bootstrap.factories.persistence'


class _UserRepo:
    """Минимальный репозиторий: только методы, которые читает bootstrap."""

    def __init__(self, existing: User | None = None) -> None:
        self.existing = existing
        self.created: list[dict[str, Any]] = []

    async def get_by_username(self, username: str) -> User | None:
        return self.existing

    def register_user(self, **kwargs: Any) -> User:
        self.created.append(kwargs)
        user = User(id=str(kwargs['user_id']), username=str(kwargs['username']), role=str(kwargs['role']))
        self.existing = user
        return user


def _container(repo: _UserRepo) -> AppContainer:
    return cast('AppContainer', SimpleNamespace(user_repo=repo))


def _handle() -> PersistenceHandle:
    return cast('PersistenceHandle', SimpleNamespace(is_postgres=False, postgres_runtime=None))


@pytest.fixture(autouse=True)
def _isolated_runtime_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Не читать личный `environment/.env.local` и не кэшировать чужой конфиг."""
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    monkeypatch.setattr(RuntimeEnvConfig, 'env_files', ())
    clear_config_cache()
    yield
    clear_config_cache()


def _set_env(monkeypatch: pytest.MonkeyPatch, *, app_env: str, role: str | None = 'admin') -> None:
    """Задать окружение bootstrap-провижининга в одном месте."""
    monkeypatch.setenv('APP_ENV', app_env)
    monkeypatch.setenv('SISYPHUS_BOOTSTRAP_USERNAME', 'admin')
    monkeypatch.setenv('SISYPHUS_BOOTSTRAP_PASSWORD', _PASSWORD)
    monkeypatch.setenv('SISYPHUS_BOOTSTRAP_USER_ID', 'usr_admin')
    if role is None:
        monkeypatch.delenv('SISYPHUS_BOOTSTRAP_ROLE', raising=False)
    else:
        monkeypatch.setenv('SISYPHUS_BOOTSTRAP_ROLE', role)
    monkeypatch.delenv('SISYPHUS_BOOTSTRAP_ALLOW_ADMIN', raising=False)


@pytest.mark.parametrize('role', ['admin', None])
async def test_prod_rejects_admin_without_allow_flag(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    role: str | None,
) -> None:
    """В prod роль admin (включая дефолт) не создаётся без allow-флага."""
    repo = _UserRepo()
    _set_env(monkeypatch, app_env='prod', role=role)

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await ensure_bootstrap_user(_container(repo), _handle())

    assert repo.created == []
    assert any(
        record.levelno == logging.ERROR and 'bootstrap-администратор запрещён' in record.getMessage()
        for record in caplog.records
    )
    assert _PASSWORD not in caplog.text


async def test_prod_allows_admin_with_explicit_flag(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Явный allow-флаг разрешает bootstrap-admin и пишет INFO с ролью."""
    repo = _UserRepo()
    _set_env(monkeypatch, app_env='prod', role='admin')
    monkeypatch.setenv('SISYPHUS_BOOTSTRAP_ALLOW_ADMIN', '1')

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await ensure_bootstrap_user(_container(repo), _handle())

    assert len(repo.created) == 1
    assert repo.created[0]['role'] == 'admin'
    created = [record for record in caplog.records if record.getMessage() == 'bootstrap-пользователь создан']
    assert created
    assert getattr(created[0], 'user_id', None) == 'usr_admin'
    assert getattr(created[0], 'role', None) == 'admin'
    assert _PASSWORD not in caplog.text


async def test_prod_allows_non_admin_bootstrap(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Обычный пользователь из env в prod не блокируется (release-gate решает отдельно)."""
    repo = _UserRepo()
    _set_env(monkeypatch, app_env='prod', role='user')

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await ensure_bootstrap_user(_container(repo), _handle())

    assert [item['role'] for item in repo.created] == ['user']
    assert any(record.getMessage() == 'bootstrap-пользователь создан' for record in caplog.records)


async def test_local_admin_is_created(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """В local поведение прежнее: admin создаётся без allow-флага."""
    repo = _UserRepo()
    _set_env(monkeypatch, app_env='local', role='admin')

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await ensure_bootstrap_user(_container(repo), _handle())

    assert [item['role'] for item in repo.created] == ['admin']
    assert _PASSWORD not in caplog.text


async def test_existing_user_is_reported_without_creation(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Повторный старт видит существующего пользователя и пишет INFO."""
    existing = User(id='usr_existing', username='admin', role='user')
    repo = _UserRepo(existing=existing)
    _set_env(monkeypatch, app_env='local', role='admin')

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await ensure_bootstrap_user(_container(repo), _handle())

    assert repo.created == []
    records = [record for record in caplog.records if record.getMessage() == 'bootstrap-пользователь уже существует']
    assert records
    assert getattr(records[0], 'user_id', None) == 'usr_existing'
    assert getattr(records[0], 'role', None) == 'user'


async def test_missing_credentials_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без пары логин/пароль провижининг не выполняется."""
    repo = _UserRepo()
    _set_env(monkeypatch, app_env='prod', role='user')
    monkeypatch.delenv('SISYPHUS_BOOTSTRAP_PASSWORD')

    await ensure_bootstrap_user(_container(repo), _handle())

    assert repo.created == []


async def test_encrypted_password_is_decrypted(monkeypatch: pytest.MonkeyPatch) -> None:
    """`enc:`-пароль из окружения расшифровывается типизированным конфигом."""
    repo = _UserRepo()
    _set_env(monkeypatch, app_env='local', role='admin')
    monkeypatch.setenv(APPLICATION_KEY_ENV, 'bootstrap-test-key')
    monkeypatch.setenv('SISYPHUS_BOOTSTRAP_PASSWORD', encrypt_value(_PASSWORD))

    await ensure_bootstrap_user(_container(repo), _handle())

    assert repo.created[0]['password'] == _PASSWORD
