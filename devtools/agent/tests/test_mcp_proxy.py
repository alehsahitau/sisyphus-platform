"""Прокси локальных MCP-серверов: DSN, безопасность и команды запуска."""

from __future__ import annotations

from pathlib import Path

import pytest

from sisyphus_devtools import environment, mcp_proxy

_LOCAL_DSN = 'postgresql+psycopg://sisyphus_user:pass@localhost:5432/sisyphus_dev'
_REMOTE_DSN = 'postgresql://user:pass@db.example.com:5432/prod'


def test_dsn_is_normalized_for_mcp() -> None:
    """SQLAlchemy-драйвер убирается: postgres-mcp ждёт обычный postgresql://."""
    assert mcp_proxy.normalize_dsn(_LOCAL_DSN) == 'postgresql://sisyphus_user:pass@localhost:5432/sisyphus_dev'


def test_only_local_dsn_is_accepted() -> None:
    """Удалённая БД запрещена: dev-сервер не должен читать чужие данные."""
    assert mcp_proxy.is_local_dsn(_LOCAL_DSN) is True
    assert mcp_proxy.is_local_dsn(_REMOTE_DSN) is False
    with pytest.raises(ValueError, match='локальной'):
        mcp_proxy.require_local_dsn(_REMOTE_DSN)
    with pytest.raises(ValueError, match='не задан'):
        mcp_proxy.require_local_dsn('')


def test_env_value_falls_back_to_dotenv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """DSN берётся из окружения, иначе из `.env` репозитория."""
    monkeypatch.setattr(environment, 'repo_root', lambda: tmp_path)
    monkeypatch.delenv('APP_ENV', raising=False)
    (tmp_path / '.env').write_text(f'DATABASE_URL={_LOCAL_DSN}\nSECRET=hidden\n', encoding='utf-8')

    assert mcp_proxy.read_env_value('DATABASE_URL', env={}) == _LOCAL_DSN
    assert mcp_proxy.read_env_value('DATABASE_URL', env={'DATABASE_URL': 'postgresql://env'}) == 'postgresql://env'
    assert mcp_proxy.read_env_value('SECRET', env={}) == ''
    assert mcp_proxy.normalize_dsn is environment.normalize_dsn


def test_server_commands_are_restricted_and_pinned() -> None:
    """Postgres запускается в restricted-режиме; Docker — отдельным сервером."""
    postgres = mcp_proxy.postgres_argv()
    docker = mcp_proxy.docker_argv()

    assert postgres[1:] == ['postgres-mcp', '--access-mode=restricted']
    assert docker[1:] == ['docker-mcp']
