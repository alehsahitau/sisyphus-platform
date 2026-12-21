"""Ошибки devtools.sync."""

from __future__ import annotations

__all__ = ['GitError', 'SyncConfigError', 'SyncError']


class SyncError(RuntimeError):
    """Базовая ошибка синхронизации."""


class SyncConfigError(SyncError):
    """Неверная конфигурация, состояние или аргументы CLI."""


class GitError(SyncError):
    """Ошибка вызова git-команды."""

    def __init__(self, command: str, returncode: int, stderr: str) -> None:
        """Сохранить команду, код возврата и stderr без запуска оболочки."""
        self.command = command
        self.returncode = returncode
        self.stderr = stderr
        detail = stderr.strip().splitlines()[-1] if stderr.strip() else 'без stderr'
        super().__init__(f'git завершился с кодом {returncode}: {detail} ({command})')
