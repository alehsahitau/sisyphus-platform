"""Процессное состояние LISTEN/NOTIFY UI: статус слушателя и ритм сверки.

Статус `disabled` (флаг выключен), `active` (прямое соединение слушает каналы)
или `degraded` (нет DSN/секрета, соединение потеряно или переподключается)
читают follower, watcher и секционные состояния. При `active` пауза ожидания
равна `reconcile_interval_seconds` (10..15 с), а сигнал будит ожидающего
немедленно; при `disabled`/`degraded` сохраняется прежний polling-ритм.
"""

from __future__ import annotations

from typing import Any, Final

__all__ = [
    'DEFAULT_RECONCILE_SECONDS',
    'STATUS_ACTIVE',
    'STATUS_DEGRADED',
    'STATUS_DISABLED',
    'active_reconcile_interval',
    'consume_sync_request',
    'error_type',
    'is_active',
    'reconcile_interval_ms',
    'reconcile_interval_seconds',
    'request_sync',
    'reset',
    'set_active',
    'set_degraded',
    'set_disabled',
    'status',
    'sync_poll_state',
]

STATUS_DISABLED: Final[str] = 'disabled'
STATUS_ACTIVE: Final[str] = 'active'
STATUS_DEGRADED: Final[str] = 'degraded'

#: Дефолт совпадает с `ListenNotifyConfig.reconcile_interval_seconds`.
DEFAULT_RECONCILE_SECONDS: Final[float] = 12.0

_STATUS = STATUS_DISABLED
_RECONCILE_SECONDS = DEFAULT_RECONCILE_SECONDS
_ERROR_TYPE = ''
_SYNC_REQUESTED = False


def status() -> str:
    """Текущий статус слушателя: `disabled`, `active` или `degraded`."""
    return _STATUS


def is_active() -> bool:
    """Слушает ли процесс пользовательские каналы в данный момент."""
    return _STATUS == STATUS_ACTIVE


def error_type() -> str:
    """Машинный код последней деградации (без DSN, секретов и PII)."""
    return _ERROR_TYPE


def reconcile_interval_seconds() -> float:
    """Интервал сверки для активного слушателя (10..15 с из конфигурации)."""
    return _RECONCILE_SECONDS


def reconcile_interval_ms() -> int:
    """Интервал сверки в миллисекундах для `data-poll-interval`."""
    return round(_RECONCILE_SECONDS * 1000)


def active_reconcile_interval() -> float | None:
    """Вернуть reconcile-интервал только для `active`, иначе `None` (fallback polling)."""
    return _RECONCILE_SECONDS if _STATUS == STATUS_ACTIVE else None


def set_disabled() -> None:
    """Слушатель выключен или остановлен: поведение polling как раньше."""
    global _STATUS, _ERROR_TYPE, _SYNC_REQUESTED  # noqa: PLW0603 - процессный статус
    _STATUS = STATUS_DISABLED
    _ERROR_TYPE = ''
    _SYNC_REQUESTED = False


def set_active(interval_seconds: float) -> None:
    """Слушатель подключён и подписан: включить reconcile-ритм."""
    global _STATUS, _RECONCILE_SECONDS, _ERROR_TYPE  # noqa: PLW0603 - процессный статус
    _STATUS = STATUS_ACTIVE
    _RECONCILE_SECONDS = _validated_interval(interval_seconds)
    _ERROR_TYPE = ''


def set_degraded(interval_seconds: float, *, error_type: str = '') -> None:
    """Слушатель недоступен или переподключается: честный `degraded`."""
    global _STATUS, _RECONCILE_SECONDS, _ERROR_TYPE  # noqa: PLW0603 - процессный статус
    _STATUS = STATUS_DEGRADED
    _RECONCILE_SECONDS = _validated_interval(interval_seconds)
    _ERROR_TYPE = str(error_type or '')


def request_sync() -> None:
    """Попросить слушатель перечислить активные токены вне очереди."""
    global _SYNC_REQUESTED  # noqa: PLW0603 - процессный флаг кооперации задач
    _SYNC_REQUESTED = True


def consume_sync_request() -> bool:
    """Прочитать и сбросить запрос внеочередной сверки подписок."""
    global _SYNC_REQUESTED  # noqa: PLW0603 - процессный флаг кооперации задач
    requested = _SYNC_REQUESTED
    _SYNC_REQUESTED = False
    return requested


def sync_poll_state(view: Any) -> None:
    """Опубликовать в состоянии раздела активный флаг и интервал fallback-опроса."""
    view.notify_active = is_active()
    view.notify_poll_ms = reconcile_interval_ms()


def reset() -> None:
    """Сбросить процессное состояние (изоляция тестов и перезапуск)."""
    global _STATUS, _RECONCILE_SECONDS, _ERROR_TYPE, _SYNC_REQUESTED  # noqa: PLW0603 - процессный статус
    _STATUS = STATUS_DISABLED
    _RECONCILE_SECONDS = DEFAULT_RECONCILE_SECONDS
    _ERROR_TYPE = ''
    _SYNC_REQUESTED = False


def _validated_interval(value: float) -> float:
    seconds = float(value)
    if seconds <= 0:
        return DEFAULT_RECONCILE_SECONDS
    return seconds
