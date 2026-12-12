"""Файловый реестр удалений вне восстанавливаемого окна PostgreSQL.

`app.deleted_users` живёт в той же БД, что и данные аккаунта, поэтому restore
бэкапа или PITR возвращает и данные, и старый tombstone. Реестр здесь —
append-only JSONL на файловой системе (или отдельном durable-томе): запись
делается до удаления и переживает восстановление БД, а `scripts/db/replay_deletions.py`
повторяет по ней удаление.

Формат строки — один JSON-объект `{"user_id": ..., "deleted_at": ...}`.
Повторный `append` того же пользователя допустим: реестр фиксирует попытки,
а replay дедуплицирует `user_id` и вызывает идемпотентное удаление.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from src.application.errors import DeletionLedgerError

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

__all__ = [
    'LEDGER_DIR_ENV',
    'LEDGER_FILENAME',
    'DeletionRecord',
    'FileDeletionLedger',
    'ledger_dir_from_env',
    'ledger_path',
    'read_deletion_records',
    'unique_user_ids',
]

#: Имя файла реестра внутри каталога.
LEDGER_FILENAME = 'deletions.jsonl'

#: Каталог реестра; абсолютный путь на отдельном durable-томе в production.
LEDGER_DIR_ENV = 'SISYPHUS_DELETION_LEDGER_DIR'

_DEFAULT_LEDGER_DIR = 'deletions'


@dataclass(frozen=True, slots=True)
class DeletionRecord:
    """Одна запись реестра: кого и когда удалили."""

    user_id: str
    deleted_at: datetime


def ledger_dir_from_env(env: Mapping[str, str] | None = None) -> Path:
    """Вернуть каталог реестра из env или локальный `deletions/`."""
    source = env if env is not None else os.environ
    raw = source.get(LEDGER_DIR_ENV, '').strip()
    return Path(raw) if raw else Path(_DEFAULT_LEDGER_DIR)


def ledger_path(directory: str | Path | None = None) -> Path:
    """Собрать путь к файлу реестра в указанном (или env) каталоге."""
    base = Path(directory) if directory is not None else ledger_dir_from_env()
    return base / LEDGER_FILENAME


def read_deletion_records(path: str | Path) -> list[DeletionRecord]:
    """Прочитать JSONL-реестр; пустые строки пропускаются.

    Raises:
        DeletionLedgerError: Файл отсутствует, недоступен или повреждён.
    """
    ledger = Path(path)
    try:
        content = ledger.read_text(encoding='utf-8')
    except FileNotFoundError as exc:
        raise DeletionLedgerError(
            'Реестр удалений не найден: replay невозможен.',
            details={'reason': 'ledger_missing'},
        ) from exc
    except OSError as exc:
        raise DeletionLedgerError(
            'Реестр удалений не читается: replay невозможен.',
            details={'reason': 'ledger_read_failed'},
        ) from exc
    records: list[DeletionRecord] = []
    for line_number, line in enumerate(content.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
            user_id = payload['user_id']
            raw_deleted_at = payload['deleted_at']
            if not isinstance(user_id, str) or not user_id or not isinstance(raw_deleted_at, str):
                raise ValueError('invalid deletion record')
            records.append(
                DeletionRecord(
                    user_id=user_id,
                    deleted_at=datetime.fromisoformat(raw_deleted_at),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise DeletionLedgerError(
                'Реестр удалений повреждён: replay остановлен.',
                details={'reason': 'ledger_corrupt', 'line': line_number},
            ) from exc
    return records


def unique_user_ids(records: Iterable[DeletionRecord]) -> list[str]:
    """Уникальные `user_id` в порядке первого появления (replay идемпотентен)."""
    return list(dict.fromkeys(record.user_id for record in records))


class FileDeletionLedger:
    """Append-only JSONL реестр удалений с `fsync` файла и каталога."""

    def __init__(self, *, directory: str | Path | None = None) -> None:
        """Запомнить каталог реестра; файловая система не трогается до `append`."""
        self._directory = Path(directory) if directory is not None else ledger_dir_from_env()
        self._path = self._directory / LEDGER_FILENAME

    @classmethod
    def from_env(cls) -> FileDeletionLedger:
        """Собрать реестр из `SISYPHUS_DELETION_LEDGER_DIR`."""
        return cls()

    @property
    def directory(self) -> Path:
        """Каталог, в котором лежит файл реестра."""
        return self._directory

    @property
    def path(self) -> Path:
        """Полный путь к JSONL-файлу реестра."""
        return self._path

    async def append(self, *, user_id: str, deleted_at: datetime) -> None:
        """Дописать запись и подтвердить её `fsync` до возврата.

        Raises:
            DeletionLedgerError: Каталог или файл недоступны для записи.
        """
        line = json.dumps(
            {'user_id': user_id, 'deleted_at': deleted_at.isoformat()},
            ensure_ascii=False,
            separators=(',', ':'),
        )
        await asyncio.to_thread(self._append_sync, f'{line}\n')

    def _append_sync(self, line: str) -> None:
        """Синхронная запись: `O_APPEND`, затем `fsync` файла и каталога."""
        try:
            self._directory.mkdir(parents=True, exist_ok=True)
            # Новый каталог должен быть виден после сбоя до создания файла.
            self._fsync_directory()
            fd = os.open(self._path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                _write_all(fd, line.encode('utf-8'))
                os.fsync(fd)
            finally:
                os.close(fd)
            # Запись файла в каталоге тоже должна пережить сбой питания.
            self._fsync_directory()
        except OSError as exc:
            raise DeletionLedgerError(
                'Реестр удалений недоступен: удаление аккаунта не выполнено.',
                details={'reason': 'ledger_write_failed'},
            ) from exc

    def _fsync_directory(self) -> None:
        """Сбросить каталог на диск там, где ОС это поддерживает.

        Windows не открывает каталог через `os.open`; на POSIX (production и
        Linux-контейнеры) каталог синхронизируется, чтобы появившийся файл не
        потерялся при сбое питания.
        """
        if os.name != 'posix':
            return
        fd = os.open(self._directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write_all(fd: int, data: bytes) -> None:
    """Дописать все байты: `os.write` может записать меньше за один вызов."""
    remaining = memoryview(data)
    while remaining:
        written = os.write(fd, remaining)
        if written <= 0:
            raise OSError('short write to deletion ledger')
        remaining = remaining[written:]
