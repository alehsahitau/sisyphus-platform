"""Границы безопасности perf: локальный DSN и уникальный namespace прогона."""

from __future__ import annotations

import os

import pytest
from devtools.audit import safety

_LOCAL_DSN = 'postgresql://sisyphus_user:pass@localhost:5432/sisyphus_dev'
_REMOTE_DSN = 'postgresql://user:pass@db.example.com:5432/prod'


def test_local_dsn_is_accepted() -> None:
    """Локальный хост и Unix-сокет не меняют данные чужой БД."""
    assert safety.require_local_dsn(_LOCAL_DSN) == _LOCAL_DSN
    assert safety.require_local_dsn('postgresql:///sisyphus_dev') == 'postgresql:///sisyphus_dev'


def test_remote_dsn_is_rejected() -> None:
    """Perf пишет в БД: удалённый хост запрещён без явного переопределения."""
    with pytest.raises(RuntimeError, match='локальный PostgreSQL'):
        safety.require_local_dsn(_REMOTE_DSN)


def test_empty_dsn_is_rejected() -> None:
    """Пустой DSN не должен молча уходить в fallback."""
    with pytest.raises(RuntimeError, match='DSN не задан'):
        safety.require_local_dsn('   ')


def test_remote_dsn_can_be_allowed_explicitly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Осознанный прогон на удалённой БД разрешается отдельной переменной."""
    monkeypatch.setenv(safety.ALLOW_REMOTE_ENV, '1')

    assert safety.require_local_dsn(_REMOTE_DSN) == _REMOTE_DSN


def test_run_prefix_is_unique_and_process_scoped() -> None:
    """Параллельные perf-сессии не удаляют строки друг друга."""
    first = safety.run_prefix(kind='run')
    second = safety.run_prefix(kind='run')

    assert first != second
    assert first.startswith(f'perf-run-{os.getpid()}-')
    assert first.endswith('-')
