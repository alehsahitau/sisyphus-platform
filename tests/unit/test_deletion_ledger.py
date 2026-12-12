"""Файловый реестр удалений: JSONL, fsync, идемпотентный replay-парсер."""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from src.application.errors import DeletionLedgerError
from src.infrastructure.persistence.identity.deletion_ledger import (
    LEDGER_FILENAME,
    FileDeletionLedger,
    ledger_dir_from_env,
    read_deletion_records,
    unique_user_ids,
)

if TYPE_CHECKING:
    from pathlib import Path

_USER = 'usr_ledger'
_OTHER = 'usr_other'
_NOW = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)


async def test_append_writes_durable_jsonl_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Запись попадает в JSONL, а `fsync` подтверждает её до возврата."""
    ledger = FileDeletionLedger(directory=tmp_path)
    fsync_calls: list[int] = []
    real_fsync = os.fsync

    def _spy(fd: int) -> None:
        fsync_calls.append(fd)
        real_fsync(fd)

    monkeypatch.setattr(os, 'fsync', _spy)
    await ledger.append(user_id=_USER, deleted_at=_NOW)

    assert fsync_calls, 'append обязан синхронизировать файл/каталог'
    path = tmp_path / LEDGER_FILENAME
    lines = path.read_text(encoding='utf-8').splitlines()
    assert lines == [f'{{"user_id":"{_USER}","deleted_at":"{_NOW.isoformat()}"}}']
    if os.name == 'posix':
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    records = read_deletion_records(path)
    assert [(record.user_id, record.deleted_at) for record in records] == [(_USER, _NOW)]


async def test_repeated_append_is_allowed_and_replay_deduplicates(tmp_path: Path) -> None:
    """Повторная запись допустима; replay обрабатывает пользователя один раз."""
    ledger = FileDeletionLedger(directory=tmp_path)

    await ledger.append(user_id=_USER, deleted_at=_NOW)
    await ledger.append(user_id=_OTHER, deleted_at=_NOW)
    await ledger.append(user_id=_USER, deleted_at=_NOW)

    records = read_deletion_records(ledger.path)
    assert [record.user_id for record in records] == [_USER, _OTHER, _USER]
    assert unique_user_ids(records) == [_USER, _OTHER]


async def test_append_wraps_filesystem_error(tmp_path: Path) -> None:
    """Каталог занят файлом: удаление не может опереться на реестр."""
    blocker = tmp_path / 'deletions'
    blocker.write_text('not a directory', encoding='utf-8')
    ledger = FileDeletionLedger(directory=blocker)

    with pytest.raises(DeletionLedgerError) as exc_info:
        await ledger.append(user_id=_USER, deleted_at=_NOW)

    assert exc_info.value.code == 'deletion_ledger_unavailable'
    assert exc_info.value.details == {'reason': 'ledger_write_failed'}


def test_read_rejects_corrupt_and_missing_ledger(tmp_path: Path) -> None:
    """Повреждённая строка и отсутствие файла останавливают replay типизированно."""
    corrupt = tmp_path / 'corrupt.jsonl'
    corrupt.write_text('{"user_id": "usr_ledger"}\n', encoding='utf-8')

    with pytest.raises(DeletionLedgerError) as corrupt_error:
        read_deletion_records(corrupt)
    assert corrupt_error.value.details == {'reason': 'ledger_corrupt', 'line': 1}

    with pytest.raises(DeletionLedgerError) as missing_error:
        read_deletion_records(tmp_path / 'absent.jsonl')
    assert missing_error.value.details == {'reason': 'ledger_missing'}


def test_ledger_dir_comes_from_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`SISYPHUS_DELETION_LEDGER_DIR` задаёт каталог реестра."""
    monkeypatch.setenv('SISYPHUS_DELETION_LEDGER_DIR', str(tmp_path))
    ledger = FileDeletionLedger.from_env()

    assert ledger_dir_from_env() == tmp_path
    assert ledger.directory == tmp_path
    assert ledger.path == tmp_path / LEDGER_FILENAME


async def test_append_round_trips_non_ascii_user_id(tmp_path: Path) -> None:
    """JSONL пишется в UTF-8 и читается обратно без потери идентификатора."""
    ledger = FileDeletionLedger(directory=tmp_path)

    await ledger.append(user_id='usr-кириллица', deleted_at=_NOW)

    records = read_deletion_records(ledger.path)
    assert [record.user_id for record in records] == ['usr-кириллица']
