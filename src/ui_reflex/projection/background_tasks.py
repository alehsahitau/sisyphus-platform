"""Проекция фоновых задач саб-агентов: статусы, агент, длительность и результат.

Правила отображения общие для серверной view-модели, веб-чата и уведомлений:
в `rx.State` и wire-ответы попадают только строки-примитивы, а внутренние
идентификаторы скрытого разговора и запусков не раскрываются.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from src.application.i18n import DEFAULT_LOCALE, resolve
from src.ui_reflex.projection.chat_format import format_duration

_log = logging.getLogger(__name__)

__all__ = [
    'BACKGROUND_TASK_STATUS_KEYS',
    'BACKGROUND_TASK_STATUS_TONES',
    'background_task_row',
    'background_task_status_label',
    'background_task_status_tone',
    'background_tasks_key',
    'background_tasks_state_key',
    'subagent_task_agent_label',
    'subagent_task_error_label',
]

#: Публичный статус задачи → ключ каталога подписи.
BACKGROUND_TASK_STATUS_KEYS: dict[str, str] = {
    'pending': 'chat.background_tasks.status_pending',
    'running': 'chat.background_tasks.status_running',
    'cancelling': 'chat.background_tasks.status_cancelling',
    'success': 'chat.background_tasks.status_success',
    'error': 'chat.background_tasks.status_error',
    'cancelled': 'chat.background_tasks.status_cancelled',
    'timeout': 'chat.background_tasks.status_timeout',
}

#: Публичный статус задачи → тон бейджа (единая шкала состояний).
BACKGROUND_TASK_STATUS_TONES: dict[str, str] = {
    'pending': 'neutral',
    'running': 'accent',
    'cancelling': 'warning',
    'success': 'success',
    'error': 'danger',
    'cancelled': 'neutral',
    'timeout': 'warning',
}

_AGENT_LABEL_KEYS: dict[str, str] = {
    'code_worker': 'agent_labels.code_worker',
    'data_analyst': 'agent_labels.data_analyst',
    'doc_analyst': 'agent_labels.doc_analyst',
    'integration_worker': 'agent_labels.integration_worker',
}

_ERROR_LABEL_KEYS: dict[str, str] = {
    'sandbox_unavailable': 'chat.background_tasks.error_sandbox_unavailable',
    'empty_result': 'chat.background_tasks.error_empty_result',
    'unexpected_interrupt': 'chat.background_tasks.error_unexpected_interrupt',
    'deadline_exceeded': 'chat.background_tasks.error_deadline_exceeded',
}

_ACTIVE_STATUSES = frozenset({'pending', 'running', 'cancelling'})


def background_tasks_key(active: int, undelivered: int, revision: str) -> str:
    """Непрозрачный ключ набора фоновых задач; пустой, если задач нет.

    Нулевые счётчики с пустой ревизией (включая прежний SQL-формат `':0'`)
    означают отсутствие задач: такой ключ совпадает с начальным состоянием
    открытого разговора и не запускает лишний запрос карточек.
    """
    if active == 0 and undelivered == 0 and revision in {'', ':0'}:
        return ''
    return f'{active}:{undelivered}:{revision}'


def background_tasks_state_key(state: Any) -> str:
    """Ключ набора задач из полей композитного состояния разговора."""
    return background_tasks_key(
        int(getattr(state, 'background_tasks_active', 0) or 0),
        int(getattr(state, 'background_tasks_undelivered', 0) or 0),
        str(getattr(state, 'background_tasks_revision', '') or ''),
    )


def _field(item: Any, name: str, default: Any = None) -> Any:
    """Прочитать поле DTO или словаря (тесты и view используют один контракт)."""
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def _text(value: Any) -> str:
    """Строковое значение без потери пустого результата."""
    return '' if value is None else str(value)


def _enum_value(value: Any) -> str:
    """Значение StrEnum либо строки в нижнем регистре."""
    raw = getattr(value, 'value', value)
    return _text(raw).strip().lower()


def _as_datetime(value: Any) -> datetime | None:
    """Разобрать время из DTO или ISO-строки состояния."""
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            _log.debug('projection: iso-время задачи не разобрано')
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _iso(value: datetime | None) -> str:
    """ISO-время с offset либо пустая строка."""
    return value.isoformat() if value is not None else ''


def background_task_status_label(status: Any, locale: str = DEFAULT_LOCALE) -> str:
    """Локализованная подпись статуса; неизвестный статус — явная пометка."""
    key = BACKGROUND_TASK_STATUS_KEYS.get(_enum_value(status))
    if key is None:
        return resolve('chat.background_tasks.status_unknown', locale)
    return resolve(key, locale)


def background_task_status_tone(status: Any) -> str:
    """Тон статуса для бейджа; неизвестный статус нейтрален."""
    return BACKGROUND_TASK_STATUS_TONES.get(_enum_value(status), 'neutral')


def subagent_task_agent_label(agent_name: str, locale: str = DEFAULT_LOCALE) -> str:
    """Подпись воркера без выдумывания известного имени для неизвестного."""
    key = _AGENT_LABEL_KEYS.get(str(agent_name or '').strip())
    if key is None:
        return resolve('chat.background_tasks.agent_unknown', locale)
    return resolve(key, locale)


def subagent_task_error_label(error_code: str, locale: str = DEFAULT_LOCALE) -> str:
    """Локализованная причина отказа задачи; пустой код — пустая строка."""
    code = str(error_code or '').strip()
    if not code:
        return ''
    key = _ERROR_LABEL_KEYS.get(code)
    if key is None:
        return resolve('chat.background_tasks.error_other', locale)
    return resolve(key, locale)


def _duration_ms(*, created_at: datetime | None, finished_at: datetime | None, now: datetime) -> int | None:
    """Длительность задачи в миллисекундах; без времени создания неизвестна."""
    if created_at is None:
        return None
    end = finished_at or now
    return max(0, int((end - created_at).total_seconds() * 1000))


def background_task_row(
    item: Any,
    *,
    locale: str = DEFAULT_LOCALE,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Собрать JSON-безопасную строку карточки фоновой задачи.

    Поля результата начинаются пустыми: текст и файлы подгружаются отдельным
    owner-scoped запросом при раскрытии, поэтому список не носит результаты в
    каждом poll-ответе.
    """
    moment = now or datetime.now(tz=UTC)
    status = _enum_value(_field(item, 'public_status', 'pending')) or 'pending'
    title = _text(_field(item, 'title', '')).strip()
    agent_name = _text(_field(item, 'agent_name', '')).strip()
    cancel_requested = bool(_field(item, 'cancel_requested', False))
    created_at = _as_datetime(_field(item, 'created_at', None))
    finished_at = _as_datetime(_field(item, 'finished_at', None))
    deadline_at = _as_datetime(_field(item, 'deadline_at', None))
    error_code = _text(_field(item, 'error_code', '')).strip()
    hidden_undelivered = bool(_field(item, 'result_undelivered', False))
    can_cancel = status in _ACTIVE_STATUSES and not cancel_requested
    duration_ms = _duration_ms(created_at=created_at, finished_at=finished_at, now=moment)
    result_available = bool(_field(item, 'has_result', False))
    return {
        'task_id': _text(_field(item, 'task_id', '')).strip(),
        'title': title,
        'agent_name': agent_name,
        'agent_label': subagent_task_agent_label(agent_name, locale),
        'status': status,
        'status_label': background_task_status_label(status, locale),
        'status_tone': background_task_status_tone(status),
        'can_cancel': 'true' if can_cancel else 'false',
        'cancel_requested': 'true' if cancel_requested else 'false',
        'error_code': error_code,
        'error_label': subagent_task_error_label(error_code, locale),
        'duration_ms': '' if duration_ms is None else str(duration_ms),
        'duration_label': format_duration(duration_ms, locale) if duration_ms is not None else '',
        'created_at_iso': _iso(created_at),
        'finished_at_iso': _iso(finished_at),
        'deadline_at_iso': _iso(deadline_at),
        'generation': _text(_field(item, 'generation', '')),
        'result_available': 'true' if result_available else 'false',
        'result_undelivered': 'true' if hidden_undelivered else 'false',
        'result_hint': resolve('chat.background_tasks.result_undelivered_hint', locale) if hidden_undelivered else '',
        'result_loaded': '0',
        'result_loading': '0',
        'result_open': '0',
        'result_error': '',
        'result_text': '',
        'result_caveat': '',
        'files': [],
    }
