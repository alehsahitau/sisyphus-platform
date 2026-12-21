"""Статусы запуска и соединения: подписи, тона и клиентские состояния.

Статус запуска приходит с сервера (`RunStatus`), статус соединения — это
клиентское состояние: ошибка чтения событий не меняет `run_status` и никогда
не превращается в `interrupted`.
"""

from __future__ import annotations

from enum import StrEnum

from src.application.events import RunStatus
from src.application.i18n import DEFAULT_LOCALE, resolve

__all__ = [
    'CONNECTION_STATUSES',
    'RUN_STATUS_KEYS',
    'RUN_STATUS_TONES',
    'ConnectionStatus',
    'run_status_label',
]

#: Человекочитаемые статусы запуска (общие для чата и workspace); источник
#: один, `idle` — начальное состояние до первого запуска.
RUN_STATUS_KEYS: dict[str, str] = {
    'idle': 'chat.status_idle',
    RunStatus.ACCEPTED.value: 'chat.status_accepted',
    RunStatus.RUNNING.value: 'chat.status_running',
    RunStatus.AWAITING_DECISION.value: 'chat.status_awaiting_decision',
    RunStatus.COMPLETED.value: 'chat.status_completed',
    RunStatus.DEGRADED.value: 'chat.status_degraded',
    RunStatus.FAILED.value: 'chat.status_failed',
    RunStatus.CANCELLED.value: 'chat.status_cancelled',
    RunStatus.INTERRUPTED.value: 'chat.status_interrupted',
}

#: Совместимое имя карты подписей; новые потребители берут `RUN_STATUS_KEYS`.
_RUN_STATUS_KEYS = RUN_STATUS_KEYS

#: Тон статуса запуска — единственный источник для бейджа и точки в чате.
RUN_STATUS_TONES: dict[str, str] = {
    RunStatus.ACCEPTED.value: 'neutral',
    RunStatus.RUNNING.value: 'accent',
    RunStatus.AWAITING_DECISION.value: 'warning',
    RunStatus.COMPLETED.value: 'success',
    RunStatus.DEGRADED.value: 'warning',
    RunStatus.FAILED.value: 'danger',
    RunStatus.CANCELLED.value: 'neutral',
    RunStatus.INTERRUPTED.value: 'danger',
}


class ConnectionStatus(StrEnum):
    """Состояние канала клиента, независимое от статуса запуска."""

    CONNECTED = 'connected'
    RECONNECTING = 'reconnecting'
    DETACHED = 'detached'


#: Допустимые значения статуса соединения для сериализации/валидации.
CONNECTION_STATUSES: frozenset[str] = frozenset(status.value for status in ConnectionStatus)


def run_status_label(status: str | RunStatus, locale: str = DEFAULT_LOCALE) -> str:
    """Вернуть человекочитаемый статус запуска на языке интерфейса."""
    value = status.value if isinstance(status, RunStatus) else str(status)
    key = RUN_STATUS_KEYS.get(value)
    return resolve(key, locale) if key is not None else value
