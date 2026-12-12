"""Replay удалений: DSN без fallback, dry-run, идемпотентность, коды выхода."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import scripts.db.replay_deletions as replay

from src.infrastructure.persistence.identity.deletion_ledger import LEDGER_FILENAME

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

_NOW = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
_DSN = 'postgresql://replay:replay@db:5432/restored'


class _AccountData:
    """Фейк удаления: считает вызовы и терпит повторного пользователя."""

    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def delete_user_data(self, *, user_id: str) -> None:
        self.deleted.append(user_id)


def _write_ledger(directory: Path, *user_ids: str) -> Path:
    """Записать валидный JSONL-реестр в каталог прогона."""
    lines = [f'{{"user_id":"{user_id}","deleted_at":"{_NOW.isoformat()}"}}' for user_id in user_ids]
    path = directory / LEDGER_FILENAME
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return path


async def test_replay_applies_deletion_once_per_user() -> None:
    """Повторный `user_id` в реестре не удваивает удаление и не ломает replay."""
    account = _AccountData()

    processed = await replay._replay_user_ids(['usr-a', 'usr-b', 'usr-a'], account_data=account)

    assert processed == 3
    assert account.deleted == ['usr-a', 'usr-b', 'usr-a']


def test_dry_run_lists_users_without_dsn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--dry-run` читает реестр без БД и без DSN."""
    _write_ledger(tmp_path, 'usr-a', 'usr-b', 'usr-a')
    monkeypatch.delenv('REPLAY_DELETIONS_DATABASE_URL', raising=False)

    assert replay.main(['--ledger-dir', str(tmp_path), '--dry-run']) == 0

    output = capsys.readouterr().out
    assert 'usr-a' in output
    assert 'пользователей 2' in output


def test_missing_dsn_is_configuration_error_even_with_database_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fallback на `DATABASE_URL` запрещён: без явного DSN — код 2."""
    _write_ledger(tmp_path, 'usr-a')
    monkeypatch.delenv('REPLAY_DELETIONS_DATABASE_URL', raising=False)
    monkeypatch.setenv('DATABASE_URL', 'postgresql://dev:dev@db:5432/sisyphus_dev')

    assert replay.main(['--ledger-dir', str(tmp_path)]) == 2


def test_missing_ledger_is_configuration_error(tmp_path: Path) -> None:
    """Без реестра replay ничего не доказывает: код 2, а не 0."""
    assert replay.main(['--ledger-dir', str(tmp_path), '--dry-run']) == 2


def test_successful_replay_uses_explicit_dsn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replay передаёт дедуплицированный список и явный DSN в удаление."""
    _write_ledger(tmp_path, 'usr-a', 'usr-b', 'usr-a')
    captured: list[tuple[str, list[str]]] = []

    async def _fake_replay(dsn: str, user_ids: Any) -> int:
        captured.append((dsn, list(user_ids)))
        return len(user_ids)

    monkeypatch.setattr(replay, '_replay', _fake_replay)

    assert replay.main(['--ledger-dir', str(tmp_path), '--dsn', _DSN]) == 0
    assert captured == [(_DSN, ['usr-a', 'usr-b'])]


def test_replay_failure_returns_non_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сбой удаления не выдаётся за успешный replay."""
    _write_ledger(tmp_path, 'usr-a')

    async def _failing_replay(dsn: str, user_ids: Any) -> int:
        raise RuntimeError('database unavailable')

    monkeypatch.setattr(replay, '_replay', _failing_replay)

    assert replay.main(['--ledger-dir', str(tmp_path), '--dsn', _DSN]) == 1
