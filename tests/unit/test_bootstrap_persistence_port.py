"""Bootstrap-провижининг использует собранный `container.user_repo`, а не второй адаптер."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from src.bootstrap.factories.persistence import ensure_bootstrap_user, provision_user
from src.domain.entities import User

if TYPE_CHECKING:
    import pytest

    from src.agent_core.persistence import PersistenceHandle
    from src.bootstrap.container import AppContainer


class _AsyncUserRepo:
    """Async-репозиторий, как PostgreSQL-адаптер, собранный в storage bundle."""

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    async def get_by_username(self, username: str) -> User | None:
        del username
        return None

    async def register_user(self, **kwargs: Any) -> User:
        self.created.append(kwargs)
        return User(id=str(kwargs['user_id']), username=str(kwargs['username']), role=str(kwargs['role']))


def _postgres_handle() -> PersistenceHandle:
    return cast(
        'PersistenceHandle',
        SimpleNamespace(
            is_postgres=True,
            postgres_runtime=SimpleNamespace(pool=object()),
        ),
    )


def _container(repo: _AsyncUserRepo) -> AppContainer:
    return cast('AppContainer', SimpleNamespace(user_repo=repo))


async def test_bootstrap_user_uses_container_repo_for_postgres_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    """Postgres-handle не создаёт второй `PostgresUserRepository` в обход storage bundle."""
    repo = _AsyncUserRepo()
    monkeypatch.setenv('APP_ENV', 'local')
    monkeypatch.setenv('SISYPHUS_BOOTSTRAP_USERNAME', 'admin')
    monkeypatch.setenv('SISYPHUS_BOOTSTRAP_PASSWORD', 'secret')
    monkeypatch.setenv('SISYPHUS_BOOTSTRAP_USER_ID', 'usr_admin')
    monkeypatch.setenv('SISYPHUS_BOOTSTRAP_ROLE', 'admin')

    await ensure_bootstrap_user(_container(repo), _postgres_handle())

    assert len(repo.created) == 1
    assert repo.created[0]['username'] == 'admin'


async def test_provision_user_uses_container_repo_for_postgres_handle() -> None:
    """CLI provisioning идёт через тот же порт, что и сервисы контейнера."""
    repo = _AsyncUserRepo()

    user = await provision_user(
        _container(repo),
        _postgres_handle(),
        user_id='usr_created',
        username='Alice',
        password='secret',  # noqa: S106 - тестовый пароль
        role='user',
    )

    assert user.id == 'usr_created'
    assert len(repo.created) == 1
