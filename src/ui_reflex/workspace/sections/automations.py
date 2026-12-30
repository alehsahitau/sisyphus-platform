"""Логика секции «Автоматизации» в настройках через `container.trigger_service`.

Модуль не зависит от Reflex и `src.domain`: `AutomationsState` только делегирует
сюда загрузку, проверку формы, создание, редактирование, переключение и удаление
триггеров. Содержимое `payload` (промпты, вопросы, заголовки) никогда не
логируется.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.application.errors import ApplicationError, InvalidCommandError, NotFoundError
from src.application.triggers import (
    CreateTriggerCommand,
    ListTriggersCommand,
    ToggleTriggerCommand,
    TriggerView,
    UpdateTriggerCommand,
)
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n import DEFAULT_LOCALE, format_datetime, plural, resolve, translate_error
from src.ui_reflex.projection import iso_moment_value
from src.ui_reflex.workspace.sections._common import locale_of, set_section_notice

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from src.bootstrap import AppContainer

__all__ = [
    'COMMON_TIMEZONES',
    'DEFAULT_AGENT_ID',
    'DEFAULT_MAX_RUNS_PER_DAY',
    'FREQUENCY_MODES',
    'INTERVAL_UNITS',
    'MAX_RUNS_PER_DAY_LIMIT',
    'MAX_TRIGGERS_PER_USER',
    'MIN_INTERVAL_SECONDS',
    'SUPPORTED_CREATE_KINDS',
    'SUPPORTED_EVENT_TYPES',
    'WEEKDAY_CODES',
    'AutomationsStateView',
    'automation_row',
    'build_schedule_from_form',
    'delete_automation',
    'load_automations',
    'open_edit_automation',
    'parse_schedule_to_form',
    'save_automation',
    'toggle_automation',
]

_log = get_logger(__name__)

#: Основной агент для напоминаний `agent_prompt` по умолчанию.
DEFAULT_AGENT_ID = 'assistant'
MAX_TRIGGERS_PER_USER = 50
MAX_TRIGGER_NAME_CHARS = 120
MAX_TITLE_CHARS = 200
MAX_TEMPLATE_CHARS = 4_000
DEFAULT_MAX_RUNS_PER_DAY = 4
MAX_RUNS_PER_DAY_LIMIT = 96
MIN_INTERVAL_SECONDS = 900
_MAX_HOUR = 23
_MAX_MINUTE = 59
_SECONDS_PER_MINUTE = 60
_SECONDS_PER_HOUR = 3_600
_SECONDS_PER_DAY = 86_400
_CRON_FIELDS_COUNT = 5
_MIN_INTERVAL_MINUTES = 15

SUPPORTED_CREATE_KINDS: tuple[str, ...] = ('research_digest', 'agent_prompt')
SUPPORTED_EVENT_TYPES: tuple[str, ...] = ('run.completed_batch',)
FREQUENCY_MODES: tuple[str, ...] = ('daily', 'weekdays', 'weekly', 'interval', 'cron', 'event')
INTERVAL_UNITS: dict[str, int] = {
    'minutes': _SECONDS_PER_MINUTE,
    'hours': _SECONDS_PER_HOUR,
    'days': _SECONDS_PER_DAY,
}
WEEKDAY_CODES: tuple[str, ...] = ('1', '2', '3', '4', '5', '6', '0')
COMMON_TIMEZONES: tuple[str, ...] = ('UTC', 'Europe/Moscow', 'Europe/Berlin', 'America/New_York')
WEBHOOK_PATH_PREFIX = '/api/v1/webhooks/triggers/'

_WEEKDAY_LABEL_KEYS: dict[str, str] = {
    '0': 'settings.auto_d0',
    '1': 'settings.auto_d1',
    '2': 'settings.auto_d2',
    '3': 'settings.auto_d3',
    '4': 'settings.auto_d4',
    '5': 'settings.auto_d5',
    '6': 'settings.auto_d6',
}

_TIME_RE = re.compile(r'^(\d{1,2}):(\d{2})$')
_DAILY_CRON_RE = re.compile(r'^(\d{1,2})\s+(\d{1,2})\s+\*\s+\*\s+\*$')
_WEEKDAYS_CRON_RE = re.compile(r'^(\d{1,2})\s+(\d{1,2})\s+\*\s+\*\s+1-5$')
_WEEKLY_CRON_RE = re.compile(r'^(\d{1,2})\s+(\d{1,2})\s+\*\s+\*\s+([0-6])$')

_KIND_LABEL_KEYS: dict[str, str] = {
    'research_digest': 'settings.auto_kind_digest',
    'agent_prompt': 'settings.auto_kind_reminder',
    'skill_curation': 'settings.auto_kind_skill',
    'memory_curation': 'settings.auto_kind_memory',
}

_EVENT_LABEL_KEYS: dict[str, str] = {
    'run.completed_batch': 'settings.auto_ev_batch',
}

_RUN_STATUS_META: dict[str, tuple[str, str]] = {
    'started': ('settings.auto_run_started', 'accent'),
    'completed': ('settings.auto_run_completed', 'success'),
    'failed': ('settings.auto_run_failed', 'danger'),
    'awaiting_decision': ('settings.auto_run_awaiting', 'warning'),
    'skipped_budget': ('settings.auto_run_budget', 'warning'),
    'skipped_paused': ('settings.auto_run_paused', 'neutral'),
    'deferred': ('settings.auto_run_deferred', 'warning'),
}

_REASON_KEY_MAP: dict[str, str] = {
    'invalid_cron': 'settings.auto_err_cron',
    'invalid_interval': 'settings.auto_err_int',
    'invalid_timezone': 'settings.auto_err_tz',
    'invalid_payload': 'settings.auto_err_payload',
    'invalid_max_runs_per_day': 'settings.auto_err_runs',
}


class AutomationsStateView(Protocol):
    """Срез полей `AutomationsState`, с которым работают функции секции."""

    locale: str
    automations: list[dict[str, str]]
    automations_unavailable: bool
    automations_load_failed: bool
    automations_limit_reached: bool
    automations_notice: str
    automations_notice_kind: str
    dialog_open: bool
    editing_trigger_id: str
    form_name: str
    form_kind: str
    form_digest_title: str
    form_question_template: str
    form_prompt_template: str
    form_conversation_mode: str
    form_webhook_enabled: bool
    form_frequency_mode: str
    form_time_hhmm: str
    form_weekday: str
    form_interval_value: str
    form_interval_unit: str
    form_cron_expr: str
    form_event_type: str
    form_timezone: str
    form_max_runs_per_day: str
    form_error: str
    _editing_agent_id: str
    _editing_skill_slugs: list[str]
    _editing_event_extras: dict[str, int]


def _interval_label(seconds: int | None, locale: str) -> str:
    """Короткая локализованная подпись интервала в днях, часах или минутах."""
    if not seconds:
        return ''
    if seconds % _SECONDS_PER_DAY == 0:
        return resolve(
            'workspace.memory.skill_schedule_interval_summary_days',
            locale,
            days=seconds // _SECONDS_PER_DAY,
        )
    if seconds % _SECONDS_PER_HOUR == 0:
        return resolve(
            'workspace.memory.skill_schedule_interval_summary_hours',
            locale,
            hours=seconds // _SECONDS_PER_HOUR,
        )
    return resolve(
        'workspace.memory.skill_schedule_interval_summary_minutes',
        locale,
        minutes=max(1, seconds // _SECONDS_PER_MINUTE),
    )


def _event_label(event_type: str | None, locale: str) -> str:
    """Человекочитаемая подпись типа события."""
    if not event_type:
        return ''
    key = _EVENT_LABEL_KEYS.get(event_type)
    return resolve(key, locale) if key is not None else event_type


def _cron_preset_summary(expr: str, timezone: str, locale: str) -> str | None:
    """Отформатировать знакомые пресеты cron человекочитаемо."""
    cleaned = expr.strip()
    if (match := _DAILY_CRON_RE.fullmatch(cleaned)) and (clock := _valid_clock(match.group(1), match.group(2))):
        label = resolve('settings.auto_freq_daily', locale)
        return f'{label}, {clock[1]:02d}:{clock[0]:02d} · {timezone}'
    if (match := _WEEKDAYS_CRON_RE.fullmatch(cleaned)) and (clock := _valid_clock(match.group(1), match.group(2))):
        label = resolve('settings.auto_freq_weekdays', locale)
        return f'{label}, {clock[1]:02d}:{clock[0]:02d} · {timezone}'
    if (match := _WEEKLY_CRON_RE.fullmatch(cleaned)) and (clock := _valid_clock(match.group(1), match.group(2))):
        label = resolve('settings.auto_freq_weekly', locale)
        day_label = resolve(_WEEKDAY_LABEL_KEYS[match.group(3)], locale)
        return f'{label} ({day_label}), {clock[1]:02d}:{clock[0]:02d} · {timezone}'
    return None


def _schedule_summary(view: TriggerView, locale: str) -> str:
    """Собрать короткую сводку расписания и часового пояса для строки списка."""
    if view.schedule_type == 'cron':
        preset = _cron_preset_summary(view.cron_expr or '', view.timezone, locale)
        if preset is not None:
            return preset
        return resolve(
            'workspace.memory.skill_schedule_cron_summary',
            locale,
            cron=view.cron_expr or '',
            timezone=view.timezone,
        )
    if view.schedule_type == 'interval':
        return resolve(
            'workspace.memory.skill_schedule_interval_timezone',
            locale,
            schedule=_interval_label(view.interval_seconds, locale),
            timezone=view.timezone,
        )
    return resolve(
        'settings.auto_sched_event',
        locale,
        event=_event_label(view.event_type, locale),
        timezone=view.timezone,
    )


def automation_row(view: TriggerView, *, locale: str = DEFAULT_LOCALE) -> dict[str, str]:
    """Спроектировать `TriggerView` в JSON-примитивную строку списка для UI."""
    kind_key = _KIND_LABEL_KEYS.get(view.kind)
    kind_label = resolve(kind_key, locale) if kind_key is not None else view.kind
    status_meta = _RUN_STATUS_META.get(view.last_status or '')
    last_status_label = resolve(status_meta[0], locale) if status_meta is not None else ''
    last_status_tone = status_meta[1] if status_meta is not None else 'neutral'
    failures = int(view.consecutive_failures or 0)
    webhook_enabled = view.kind == 'agent_prompt' and view.payload.get('webhook_enabled') is True
    # На паузе `ToggleTriggerUseCase` сохраняет старое `next_fire_at`: в UI не
    # вводим пользователя в заблуждение будущей датой выключенного триггера.
    next_fire = view.next_fire_at if view.enabled else None
    return {
        'trigger_id': view.trigger_id,
        'name': view.name,
        'kind': view.kind,
        'kind_label': kind_label,
        'kind_tone': 'accent' if view.kind == 'research_digest' else 'neutral',
        'schedule_type': view.schedule_type,
        'timezone': view.timezone,
        'schedule_label': _schedule_summary(view, locale),
        'enabled': '1' if view.enabled else '0',
        'enabled_label': resolve(
            'workspace.memory.skill_schedule_enabled' if view.enabled else 'settings.auto_paused',
            locale,
        ),
        'enabled_tone': 'success' if view.enabled else 'neutral',
        'max_runs_per_day': str(view.max_runs_per_day),
        'next_fire_at': format_datetime(next_fire, locale),
        'next_fire_at_iso': iso_moment_value(next_fire),
        'last_fired_at': format_datetime(view.last_fired_at, locale),
        'last_fired_at_iso': iso_moment_value(view.last_fired_at),
        'last_status': view.last_status or '',
        'last_status_label': last_status_label,
        'last_status_tone': last_status_tone,
        'consecutive_failures': str(failures),
        'failures_label': plural(failures, 'workspace.memory.skill_schedule_failures', locale) if failures else '',
        'webhook_enabled': '1' if webhook_enabled else '0',
        'webhook_path': f'{WEBHOOK_PATH_PREFIX}{view.trigger_id}' if webhook_enabled else '',
    }


def _valid_clock(minute_raw: str, hour_raw: str) -> tuple[int, int] | None:
    """Проверить пару (минута, час) cron-пресета."""
    minute = int(minute_raw)
    hour = int(hour_raw)
    if 0 <= minute <= _MAX_MINUTE and 0 <= hour <= _MAX_HOUR:
        return minute, hour
    return None


def parse_schedule_to_form(view: TriggerView) -> dict[str, str]:
    """Разложить расписание `TriggerView` на поля диалога редактирования."""
    result: dict[str, str] = {
        'frequency_mode': 'daily',
        'time_hhmm': '09:00',
        'weekday': '1',
        'interval_value': '1',
        'interval_unit': 'hours',
        'cron_expr': str(view.cron_expr or ''),
        'event_type': str(view.event_type or SUPPORTED_EVENT_TYPES[0]),
    }
    if view.schedule_type == 'cron':
        expr = str(view.cron_expr or '').strip()
        if (match := _DAILY_CRON_RE.fullmatch(expr)) and (clock := _valid_clock(match.group(1), match.group(2))):
            result['frequency_mode'] = 'daily'
            result['time_hhmm'] = f'{clock[1]:02d}:{clock[0]:02d}'
        elif (match := _WEEKDAYS_CRON_RE.fullmatch(expr)) and (clock := _valid_clock(match.group(1), match.group(2))):
            result['frequency_mode'] = 'weekdays'
            result['time_hhmm'] = f'{clock[1]:02d}:{clock[0]:02d}'
        elif (match := _WEEKLY_CRON_RE.fullmatch(expr)) and (clock := _valid_clock(match.group(1), match.group(2))):
            result['frequency_mode'] = 'weekly'
            result['time_hhmm'] = f'{clock[1]:02d}:{clock[0]:02d}'
            result['weekday'] = match.group(3)
        else:
            result['frequency_mode'] = 'cron'
            result['cron_expr'] = expr
        return result

    if view.schedule_type == 'interval':
        result['frequency_mode'] = 'interval'
        seconds = int(view.interval_seconds or MIN_INTERVAL_SECONDS)
        if seconds >= _SECONDS_PER_DAY and seconds % _SECONDS_PER_DAY == 0:
            result['interval_value'] = str(seconds // _SECONDS_PER_DAY)
            result['interval_unit'] = 'days'
        elif seconds >= _SECONDS_PER_HOUR and seconds % _SECONDS_PER_HOUR == 0:
            result['interval_value'] = str(seconds // _SECONDS_PER_HOUR)
            result['interval_unit'] = 'hours'
        else:
            result['interval_value'] = str(max(_MIN_INTERVAL_MINUTES, seconds // _SECONDS_PER_MINUTE))
            result['interval_unit'] = 'minutes'
        return result

    result['frequency_mode'] = 'event'
    return result


def _parse_hhmm(raw: str) -> tuple[int, int] | None:
    """Разобрать время `HH:MM` в (hour, minute)."""
    match = _TIME_RE.fullmatch((raw or '').strip())
    if match is None:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2))
    if 0 <= hour <= _MAX_HOUR and 0 <= minute <= _MAX_MINUTE:
        return hour, minute
    return None


def _parse_positive_int(raw: str) -> int | None:
    """Разобрать положительное целое из текстового поля формы."""
    text = (raw or '').strip()
    if not text or not text.isdigit():
        return None
    value = int(text)
    return value if value > 0 else None


def _preset_cron_expr(mode: str, time_hhmm: str, weekday: str, locale: str) -> tuple[str | None, str]:
    """Собрать cron из дневного, будничного или еженедельного пресета."""
    parsed_time = _parse_hhmm(time_hhmm)
    if parsed_time is None:
        return None, resolve('settings.auto_err_time', locale)
    hour, minute = parsed_time
    if mode == 'daily':
        return f'{minute} {hour} * * *', ''
    if mode == 'weekdays':
        return f'{minute} {hour} * * 1-5', ''
    day = (weekday or '').strip()
    if day not in WEEKDAY_CODES:
        day = '1'
    return f'{minute} {hour} * * {day}', ''


def _schedule_dict(
    *,
    schedule_type: str,
    timezone: str,
    max_runs_per_day: int,
    cron_expr: str | None = None,
    interval_seconds: int | None = None,
    event_type: str | None = None,
) -> dict[str, Any]:
    """Собрать нормализованный словарь параметров расписания."""
    return {
        'schedule_type': schedule_type,
        'cron_expr': cron_expr,
        'interval_seconds': interval_seconds,
        'event_type': event_type,
        'timezone': timezone,
        'max_runs_per_day': max_runs_per_day,
    }


def _validate_tz_and_runs(view: AutomationsStateView, locale: str) -> tuple[tuple[str, int] | None, str]:
    """Проверить часовой пояс IANA и дневной лимит запусков."""
    tz_clean = (view.form_timezone or '').strip()
    if not tz_clean:
        return None, resolve('settings.auto_err_tz', locale)
    try:
        ZoneInfo(tz_clean)
    except ZoneInfoNotFoundError, ValueError:
        return None, resolve('settings.auto_err_tz', locale)
    max_runs = _parse_positive_int(view.form_max_runs_per_day)
    if max_runs is None or max_runs > MAX_RUNS_PER_DAY_LIMIT:
        return None, resolve('settings.auto_err_runs', locale)
    return (tz_clean, max_runs), ''


def _build_mode_schedule(
    view: AutomationsStateView,
    *,
    timezone: str,
    max_runs: int,
    locale: str,
) -> tuple[dict[str, Any] | None, str]:
    """Построить параметры расписания по выбранному режиму частоты."""
    mode = (view.form_frequency_mode or '').strip()
    result: tuple[dict[str, Any] | None, str] = (None, resolve('settings.auto_err_cron', locale))
    if mode in ('daily', 'weekdays', 'weekly'):
        expr, err = _preset_cron_expr(mode, view.form_time_hhmm, view.form_weekday, locale)
        result = (
            (_schedule_dict(schedule_type='cron', timezone=timezone, max_runs_per_day=max_runs, cron_expr=expr), '')
            if expr is not None
            else (None, err)
        )
    elif mode == 'cron':
        expr = ' '.join((view.form_cron_expr or '').strip().split())
        if len(expr.split(' ')) == _CRON_FIELDS_COUNT:
            result = (
                _schedule_dict(schedule_type='cron', timezone=timezone, max_runs_per_day=max_runs, cron_expr=expr),
                '',
            )
    elif mode == 'interval':
        count = _parse_positive_int(view.form_interval_value)
        factor = INTERVAL_UNITS.get((view.form_interval_unit or '').strip())
        result = (
            (
                _schedule_dict(
                    schedule_type='interval',
                    timezone=timezone,
                    max_runs_per_day=max_runs,
                    interval_seconds=count * factor,
                ),
                '',
            )
            if count is not None and factor is not None and count * factor >= MIN_INTERVAL_SECONDS
            else (None, resolve('settings.auto_err_int', locale))
        )
    elif mode == 'event':
        ev = (view.form_event_type or '').strip()
        result = (
            (_schedule_dict(schedule_type='event', timezone=timezone, max_runs_per_day=max_runs, event_type=ev), '')
            if ev in SUPPORTED_EVENT_TYPES
            else (None, resolve('settings.auto_err_ev', locale))
        )
    return result


def build_schedule_from_form(view: AutomationsStateView, *, locale: str) -> tuple[dict[str, Any] | None, str]:
    """Проверить расписание, часовой пояс и дневной лимит перед вызовом сервиса.

    Returns:
        Пара `(schedule_dict, '')` при успехе или `(None, localized_error)`.
    """
    base, err = _validate_tz_and_runs(view, locale)
    if base is None:
        return None, err
    tz_clean, max_runs = base
    return _build_mode_schedule(view, timezone=tz_clean, max_runs=max_runs, locale=locale)


def _build_digest_payload(view: AutomationsStateView, locale: str) -> tuple[dict[str, Any] | None, str]:
    """Собрать и проверить payload для `research_digest`."""
    title = (view.form_digest_title or '').strip()
    if not title or len(title) > MAX_TITLE_CHARS:
        return None, resolve('settings.auto_err_title', locale)
    question = (view.form_question_template or '').strip()
    if not question or len(question) > MAX_TEMPLATE_CHARS:
        return None, resolve('settings.auto_err_tpl', locale)
    return {'title': title, 'question_template': question}, ''


def _build_reminder_payload(view: AutomationsStateView, locale: str) -> tuple[dict[str, Any] | None, str]:
    """Собрать и проверить payload для `agent_prompt` с сохранением скрытых полей."""
    prompt = (view.form_prompt_template or '').strip()
    if not prompt or len(prompt) > MAX_TEMPLATE_CHARS:
        return None, resolve('settings.auto_err_tpl', locale)
    conv_mode = (view.form_conversation_mode or '').strip()
    if conv_mode not in ('dedicated', 'new'):
        conv_mode = 'dedicated'
    agent_id = (view._editing_agent_id or '').strip() or DEFAULT_AGENT_ID
    payload: dict[str, Any] = {
        'agent_id': agent_id,
        'prompt_template': prompt,
        'conversation_mode': conv_mode,
    }
    if view._editing_skill_slugs:
        payload['attached_skill_slugs'] = list(view._editing_skill_slugs)
    if view.form_webhook_enabled:
        payload['webhook_enabled'] = True
    return payload, ''


def _build_payload(
    view: AutomationsStateView,
    *,
    kind: str,
    schedule_type: str,
    locale: str,
) -> tuple[dict[str, Any] | None, str]:
    """Собрать и проверить payload триггера без потери существующих полей."""
    if kind == 'research_digest':
        payload, err = _build_digest_payload(view, locale)
    elif kind == 'agent_prompt':
        payload, err = _build_reminder_payload(view, locale)
    elif kind in ('skill_curation', 'memory_curation') and view.editing_trigger_id:
        payload, err = {}, ''
    else:
        return None, resolve('settings.auto_err_payload', locale)

    if payload is None:
        return None, err

    if schedule_type == 'event' and view._editing_event_extras:
        for key, value in view._editing_event_extras.items():
            if key in ('stale_days', 'min_completed') and isinstance(value, int):
                payload[key] = value
    return payload, ''


def _is_not_found(exc: Exception) -> bool:
    """Проверить, что триггер уже удалён или недоступен владельцу."""
    return isinstance(exc, NotFoundError) or getattr(exc, 'code', '') in ('not_found', 'trigger_not_found')


def _automation_error(exc: Exception, locale: str, *, mutation: bool = False) -> str:
    """Перевести ошибку сервиса триггеров в безопасный текст каталога."""
    if isinstance(exc, InvalidCommandError):
        reason = str(exc.details.get('reason') or '')
        if reason == 'trigger_limit_reached':
            return resolve('settings.auto_limit', locale, limit=MAX_TRIGGERS_PER_USER)
        mapped_key = _REASON_KEY_MAP.get(reason)
        if mapped_key is not None:
            return resolve(mapped_key, locale)
        return translate_error(exc.code, locale)
    if isinstance(exc, ApplicationError):
        return translate_error(exc.code, locale)
    if mutation:
        return resolve('errors.unknown_outcome', locale)
    return resolve('settings.auto_act_err', locale)


def _service(container: AppContainer) -> Any | None:
    """Вернуть сервис триггеров контейнера, если он подключён на стенде."""
    return getattr(container, 'trigger_service', None)


async def load_automations(
    view: AutomationsStateView,
    container: AppContainer,
    *,
    user_id: str,
    keep_notice: bool = False,
) -> None:
    """Загрузить список автоматизаций владельца и обновить флаги состояния."""
    locale = locale_of(view)
    service = _service(container)
    if service is None:
        view.automations = []
        view.automations_unavailable = True
        view.automations_load_failed = False
        view.automations_limit_reached = False
        if not keep_notice:
            set_section_notice(view, 'automations', '', 'info')
        return

    view.automations_unavailable = False
    try:
        items = await service.list(ListTriggersCommand(user_id=user_id, limit=MAX_TRIGGERS_PER_USER))
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.error(
            'settings.automations: не удалось загрузить список триггеров',
            extra={'user_id': user_id, 'error_type': type(exc).__name__},
            exc_info=True,
        )
        view.automations_load_failed = True
        if not keep_notice:
            view.automations = []
            view.automations_limit_reached = False
            set_section_notice(view, 'automations', resolve('settings.auto_load_err', locale), 'error')
        return

    view.automations_load_failed = False
    view.automations = [automation_row(item, locale=locale) for item in items]
    view.automations_limit_reached = len(items) >= MAX_TRIGGERS_PER_USER
    if keep_notice:
        return
    if view.automations_limit_reached:
        set_section_notice(
            view,
            'automations',
            resolve('settings.auto_limit', locale, limit=MAX_TRIGGERS_PER_USER),
            'info',
        )
    else:
        set_section_notice(view, 'automations', '', 'info')


async def open_edit_automation(
    view: AutomationsStateView,
    container: AppContainer,
    *,
    user_id: str,
    trigger_id: str,
    reload: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Прочитать актуальный `TriggerView` владельца и заполнить диалог редактирования."""
    locale = locale_of(view)
    service = _service(container)
    if service is None:
        view.automations_unavailable = True
        set_section_notice(view, 'automations', resolve('settings.auto_unavailable', locale), 'error')
        return

    try:
        item: TriggerView = await service.get(user_id=user_id, trigger_id=trigger_id)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'settings.automations: не удалось открыть триггер на редактирование',
            extra={'user_id': user_id, 'trigger_id': trigger_id, 'error_type': type(exc).__name__},
        )
        set_section_notice(view, 'automations', _automation_error(exc, locale), 'error')
        if _is_not_found(exc) and reload is not None:
            await reload()
        return

    sched = parse_schedule_to_form(item)
    payload = dict(item.payload or {})
    view.editing_trigger_id = item.trigger_id
    view.form_name = item.name
    view.form_kind = item.kind
    view.form_digest_title = str(payload.get('title') or '')
    view.form_question_template = str(payload.get('question_template') or payload.get('prompt_template') or '')
    view.form_prompt_template = str(payload.get('prompt_template') or '')
    conv_mode = str(payload.get('conversation_mode') or 'dedicated')
    view.form_conversation_mode = conv_mode if conv_mode in ('dedicated', 'new') else 'dedicated'
    view.form_webhook_enabled = item.kind == 'agent_prompt' and payload.get('webhook_enabled') is True
    view.form_frequency_mode = sched['frequency_mode']
    view.form_time_hhmm = sched['time_hhmm']
    view.form_weekday = sched['weekday']
    view.form_interval_value = sched['interval_value']
    view.form_interval_unit = sched['interval_unit']
    view.form_cron_expr = sched['cron_expr']
    view.form_event_type = sched['event_type']
    view.form_timezone = item.timezone
    view.form_max_runs_per_day = str(item.max_runs_per_day)
    view.form_error = ''
    view._editing_agent_id = str(payload.get('agent_id') or DEFAULT_AGENT_ID)
    raw_slugs = payload.get('attached_skill_slugs')
    view._editing_skill_slugs = [str(s) for s in raw_slugs] if isinstance(raw_slugs, (list, tuple)) else []
    extras: dict[str, int] = {}
    for key in ('stale_days', 'min_completed'):
        val = payload.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            extras[key] = val
    view._editing_event_extras = extras
    view.dialog_open = True


async def _resolve_edit_target(
    view: AutomationsStateView,
    service: Any,
    *,
    user_id: str,
    locale: str,
    reload: Callable[[], Awaitable[None]],
) -> tuple[str, bool] | None:
    """Перечитать редактируемый триггер для сохранения `kind` и `enabled`."""
    try:
        current: TriggerView = await service.get(user_id=user_id, trigger_id=view.editing_trigger_id)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'settings.automations: не удалось перечитать триггер перед сохранением',
            extra={'user_id': user_id, 'trigger_id': view.editing_trigger_id, 'error_type': type(exc).__name__},
        )
        if _is_not_found(exc):
            view.dialog_open = False
            view.editing_trigger_id = ''
            view.form_error = ''
            set_section_notice(view, 'automations', _automation_error(exc, locale), 'error')
            await reload()
            return None
        view.form_error = _automation_error(exc, locale)
        return None
    return current.kind, current.enabled


async def save_automation(
    view: AutomationsStateView,
    container: AppContainer,
    *,
    user_id: str,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Создать новую автоматизацию или сохранить изменения существующей."""
    locale = locale_of(view)
    service = _service(container)
    if service is None:
        view.automations_unavailable = True
        view.form_error = resolve('settings.auto_unavailable', locale)
        return

    name = (view.form_name or '').strip()
    if not name or len(name) > MAX_TRIGGER_NAME_CHARS:
        view.form_error = resolve('settings.auto_err_name', locale)
        return

    schedule, schedule_error = build_schedule_from_form(view, locale=locale)
    if schedule is None:
        view.form_error = schedule_error
        return

    is_edit = bool(view.editing_trigger_id)
    if is_edit:
        target = await _resolve_edit_target(view, service, user_id=user_id, locale=locale, reload=reload)
        if target is None:
            return
        effective_kind, effective_enabled = target
    else:
        effective_kind = (view.form_kind or '').strip()
        effective_enabled = True

    payload, payload_error = _build_payload(
        view,
        kind=effective_kind,
        schedule_type=schedule['schedule_type'],
        locale=locale,
    )
    if payload is None:
        view.form_error = payload_error
        return

    try:
        if is_edit:
            await service.update(
                UpdateTriggerCommand(
                    user_id=user_id,
                    trigger_id=view.editing_trigger_id,
                    name=name,
                    kind=effective_kind,
                    schedule_type=schedule['schedule_type'],
                    cron_expr=schedule['cron_expr'],
                    timezone=schedule['timezone'],
                    interval_seconds=schedule['interval_seconds'],
                    event_type=schedule['event_type'],
                    payload=payload,
                    enabled=effective_enabled,
                    max_runs_per_day=schedule['max_runs_per_day'],
                )
            )
            notice_key = 'settings.auto_updated'
        else:
            await service.create(
                CreateTriggerCommand(
                    user_id=user_id,
                    name=name,
                    kind=effective_kind,
                    schedule_type=schedule['schedule_type'],
                    cron_expr=schedule['cron_expr'],
                    timezone=schedule['timezone'],
                    interval_seconds=schedule['interval_seconds'],
                    event_type=schedule['event_type'],
                    payload=payload,
                    max_runs_per_day=schedule['max_runs_per_day'],
                )
            )
            notice_key = 'settings.auto_created'
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'settings.automations: сохранение триггера отклонено',
            extra={
                'user_id': user_id,
                'trigger_id': view.editing_trigger_id or 'new',
                'kind': effective_kind,
                'schedule_type': schedule['schedule_type'],
                'error_type': type(exc).__name__,
                'code': getattr(exc, 'code', ''),
            },
        )
        view.form_error = _automation_error(exc, locale, mutation=True)
        return

    _log.info(
        'settings.automations: триггер сохранён',
        extra={
            'user_id': user_id,
            'trigger_id': view.editing_trigger_id or 'new',
            'kind': effective_kind,
            'schedule_type': schedule['schedule_type'],
        },
    )
    view.form_error = ''
    view.dialog_open = False
    view.editing_trigger_id = ''
    set_section_notice(view, 'automations', resolve(notice_key, locale), 'success')
    await reload()


async def toggle_automation(
    view: AutomationsStateView,
    container: AppContainer,
    *,
    user_id: str,
    trigger_id: str,
    enabled: bool,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Включить или поставить на паузу автоматизацию владельца."""
    locale = locale_of(view)
    service = _service(container)
    if service is None:
        view.automations_unavailable = True
        set_section_notice(view, 'automations', resolve('settings.auto_unavailable', locale), 'error')
        return

    try:
        await service.toggle(ToggleTriggerCommand(user_id=user_id, trigger_id=trigger_id, enabled=bool(enabled)))
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'settings.automations: переключение триггера отклонено',
            extra={
                'user_id': user_id,
                'trigger_id': trigger_id,
                'enabled': bool(enabled),
                'error_type': type(exc).__name__,
                'code': getattr(exc, 'code', ''),
            },
        )
        set_section_notice(view, 'automations', _automation_error(exc, locale, mutation=True), 'error')
        if _is_not_found(exc):
            await reload()
        return

    notice_key = 'settings.auto_enabled' if enabled else 'settings.auto_paused_ok'
    set_section_notice(view, 'automations', resolve(notice_key, locale), 'success')
    await reload()


async def delete_automation(
    view: AutomationsStateView,
    container: AppContainer,
    *,
    user_id: str,
    trigger_id: str,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Удалить автоматизацию владельца после подтверждения."""
    locale = locale_of(view)
    service = _service(container)
    if service is None:
        view.automations_unavailable = True
        set_section_notice(view, 'automations', resolve('settings.auto_unavailable', locale), 'error')
        return

    try:
        await service.delete(user_id=user_id, trigger_id=trigger_id)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'settings.automations: удаление триггера отклонено',
            extra={
                'user_id': user_id,
                'trigger_id': trigger_id,
                'error_type': type(exc).__name__,
                'code': getattr(exc, 'code', ''),
            },
        )
        set_section_notice(view, 'automations', _automation_error(exc, locale, mutation=True), 'error')
        if _is_not_found(exc):
            await reload()
        return

    if view.editing_trigger_id == trigger_id:
        view.dialog_open = False
        view.editing_trigger_id = ''
    set_section_notice(view, 'automations', resolve('settings.auto_deleted', locale), 'success')
    await reload()
