"""Единый JSON-контракт ответов toolkit.

Каждая команда возвращает один envelope: `status`, `operation`, `reason`,
`retryable`, `artifacts` и `details`. Статусы не «улучшаются»: `blocked` и
`skipped` остаются собой, чтобы агент не принял недоступную проверку за успех.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass, field
from typing import Any, Literal

Status = Literal['ok', 'warn', 'skipped', 'blocked', 'failed']

EXIT_CODES: dict[str, int] = {'ok': 0, 'warn': 0, 'skipped': 0, 'blocked': 2, 'failed': 1}


@dataclass(frozen=True)
class Check:
    """Результат одной проверки внутри команды."""

    name: str
    status: Status
    detail: str = ''
    exit_code: int | None = None
    log: str = ''

    def as_dict(self) -> dict[str, Any]:
        """Представить проверку в JSON-совместимом виде."""
        return {
            'name': self.name,
            'status': self.status,
            'detail': self.detail,
            'exit_code': self.exit_code,
            'log': self.log,
        }


@dataclass
class Result:
    """Envelope ответа CLI."""

    operation: str
    status: Status = 'ok'
    reason: str = ''
    retryable: bool = False
    artifacts: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        """Собрать стабильный словарь ответа."""
        return {
            'status': self.status,
            'operation': self.operation,
            'reason': self.reason,
            'retryable': self.retryable,
            'artifacts': list(self.artifacts),
            'details': self.details,
        }

    def emit(self) -> int:
        """Напечатать JSON и вернуть код выхода для `SystemExit`."""
        reconfigure = getattr(sys.stdout, 'reconfigure', None)
        if callable(reconfigure):
            reconfigure(encoding='utf-8', errors='replace')
        print(json.dumps(self.as_dict(), ensure_ascii=False, indent=2))
        return EXIT_CODES[self.status]


def worst(statuses: list[Status]) -> Status:
    """Свернуть статусы: `failed` > `blocked` > `warn` > `skipped` > `ok`."""
    order: list[Status] = ['failed', 'blocked', 'warn', 'skipped', 'ok']
    for candidate in order:
        if candidate in statuses:
            return candidate
    return 'ok'
