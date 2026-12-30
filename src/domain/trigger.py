"""Пользовательский триггер: расписание, payload и история срабатываний.

Триггер принадлежит владельцу и задаёт, что запускать по cron, интервалу или
событию. Домен проверяет форму payload по виду триггера, но не выполняет
сценарии и не знает про хранилище. Секреты и текст промпта не попадают в
логи и никогда не логируются из этого модуля.
"""

from __future__ import annotations

import hashlib
import re
import string
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from src.domain.schedule import local_day_bounds as _schedule_day_bounds, validate_timezone

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'DEFAULT_MAX_RUNS_PER_DAY',
    'FAILURE_DISABLE_THRESHOLD',
    'MAX_PROMPT_TEMPLATE_CHARS',
    'MAX_TRIGGERS_PER_USER',
    'MAX_TRIGGER_NAME_CHARS',
    'TRIGGER_RUN_STATUSES',
    'TriggerEventType',
    'TriggerFireState',
    'TriggerKind',
    'TriggerPayload',
    'TriggerRun',
    'TriggerRunStatus',
    'TriggerRunSync',
    'TriggerScheduleType',
    'UserTrigger',
    'WebhookReservation',
    'WebhookReservationKind',
    'local_day_bounds',
    'new_trigger_id',
    'new_trigger_run_id',
    'normalize_timezone',
    'render_trigger_template',
    'utc_now',
    'validate_template',
    'validate_trigger_payload',
    'webhook_budget_skip_run_id',
]

DEFAULT_MAX_RUNS_PER_DAY = 4
MAX_RUNS_PER_DAY_LIMIT = 96
MAX_TRIGGERS_PER_USER = 50
MAX_PROMPT_TEMPLATE_CHARS = 4_000
MAX_TITLE_CHARS = 200
MAX_TRIGGER_NAME_CHARS = 120
MAX_AGENT_ID_CHARS = 100
MAX_SKILL_SLUGS = 20
FAILURE_DISABLE_THRESHOLD = 5
MAX_CONSECUTIVE_FAILURES = 32_767
EVENT_DEBOUNCE_SECONDS = 900

_SLUG_RE = re.compile(r'^[a-z0-9][a-z0-9-]{0,63}$')
_ALLOWED_PLACEHOLDERS = frozenset({'date', 'trigger_name'})
_COMMON_EVENT_KEYS = frozenset({'stale_days', 'min_completed'})
_KIND_KEYS: dict[str, frozenset[str]] = {
    'agent_prompt': frozenset(
        {'agent_id', 'prompt_template', 'attached_skill_slugs', 'conversation_mode', 'webhook_enabled'}
    ),
    'skill_curation': frozenset(),
    'memory_curation': frozenset(),
    'research_digest': frozenset({'title', 'question_template', 'prompt_template'}),
}


class TriggerKind(StrEnum):
    """Что запускает триггер."""

    AGENT_PROMPT = 'agent_prompt'
    SKILL_CURATION = 'skill_curation'
    MEMORY_CURATION = 'memory_curation'
    RESEARCH_DIGEST = 'research_digest'


class TriggerScheduleType(StrEnum):
    """Как вычисляется момент срабатывания."""

    CRON = 'cron'
    INTERVAL = 'interval'
    EVENT = 'event'


class TriggerEventType(StrEnum):
    """Поддерживаемые событийные триггеры."""

    RUN_COMPLETED_BATCH = 'run.completed_batch'


class TriggerRunStatus(StrEnum):
    """Состояние срабатывания триггера."""

    STARTED = 'started'
    COMPLETED = 'completed'
    FAILED = 'failed'
    AWAITING_DECISION = 'awaiting_decision'
    SKIPPED_BUDGET = 'skipped_budget'
    SKIPPED_PAUSED = 'skipped_paused'
    DEFERRED = 'deferred'


TRIGGER_RUN_STATUSES: frozenset[str] = frozenset(status.value for status in TriggerRunStatus)
_ACTIVE_RUN_STATUSES = frozenset({TriggerRunStatus.STARTED.value, TriggerRunStatus.AWAITING_DECISION.value})


def validate_template(template: str, *, field_name: str = 'prompt_template') -> str:
    """Проверить шаблон промпта: только `{date}` и `{trigger_name}`, без format-spec.

    Синтаксические ошибки фигурных скобок и неизвестные поля отклоняются до
    сохранения триггера, чтобы срабатывание не падало в рантайме.

    Raises:
        ValueError: Шаблон пуст, слишком длинный или содержит опасное поле.
    """
    if not isinstance(template, str) or not template.strip():
        raise ValueError(f'{field_name}: шаблон не может быть пустым.')
    if len(template) > MAX_PROMPT_TEMPLATE_CHARS:
        raise ValueError(f'{field_name}: длина больше {MAX_PROMPT_TEMPLATE_CHARS} символов.')
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError as exc:
        raise ValueError(f'{field_name}: некорректные фигурные скобки.') from exc
    for _literal, field_name_part, format_spec, conversion in parsed:
        if field_name_part is None:
            continue
        if field_name_part not in _ALLOWED_PLACEHOLDERS:
            raise ValueError(f'{field_name}: недопустимая подстановка {{{field_name_part}}}.')
        if format_spec or conversion:
            raise ValueError(f'{field_name}: подстановки не поддерживают формат и преобразования.')
    return template


def render_trigger_template(
    template: str,
    *,
    trigger_name: str,
    fired_at: datetime,
    timezone: str,
) -> str:
    """Безопасно подставить `{date}` и `{trigger_name}` в шаблон.

    Подстановка литеральная, без `eval` и без доступа к атрибутам. `{date}` —
    локальная дата срабатывания в часовом поясе триггера.
    """
    validate_template(template)
    tz = validate_timezone(timezone)
    local_date = fired_at.astimezone(tz).date().isoformat()
    replacements = {'date': local_date, 'trigger_name': trigger_name}
    parts: list[str] = []
    for literal, field_name, _format_spec, _conversion in string.Formatter().parse(template):
        parts.append(literal)
        if field_name is None:
            continue
        parts.append(replacements[field_name])
    return ''.join(parts)


def _require_str(raw: Mapping[str, Any], key: str, *, max_length: int) -> str:
    """Прочитать непустую строку из payload без логирования значения."""
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'Параметр payload {key} обязателен и должен быть непустой строкой.')
    normalized = str(value.strip())
    if len(normalized) > max_length:
        raise ValueError(f'Параметр payload {key} длиннее {max_length} символов.')
    return normalized


def _validate_slugs(raw: Mapping[str, Any]) -> tuple[str, ...]:
    """Проверить список slug пользовательских скиллов."""
    value = raw.get('attached_skill_slugs', ())
    if not isinstance(value, (list, tuple)):
        raise ValueError('Параметр payload attached_skill_slugs должен быть списком строк.')
    if len(value) > MAX_SKILL_SLUGS:
        raise ValueError(f'Слишком много скиллов: максимум {MAX_SKILL_SLUGS}.')
    slugs: list[str] = []
    for item in value:
        if not isinstance(item, str) or not _SLUG_RE.fullmatch(item.strip()):
            raise ValueError('Параметр payload attached_skill_slugs содержит некорректный slug.')
        slug = item.strip()
        if slug not in slugs:
            slugs.append(slug)
    return tuple(slugs)


def _event_extras(raw: Mapping[str, Any], *, kind: str, schedule_type: str) -> tuple[int | None, int | None]:
    """Проверить параметры событийных триггеров."""
    stale_days = _optional_int(raw, 'stale_days', 1, 365)
    min_completed = _optional_int(raw, 'min_completed', 1, 100)
    if schedule_type != TriggerScheduleType.EVENT.value and ('stale_days' in raw or 'min_completed' in raw):
        raise ValueError(f'{kind}: параметры события допустимы только для schedule_type=event.')
    return stale_days, min_completed


def _optional_int(raw: Mapping[str, Any], key: str, minimum: int, maximum: int) -> int | None:
    """Проверить необязательное целое поле payload."""
    if key not in raw:
        return None
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ValueError(f'Параметр payload {key} должен быть целым в диапазоне {minimum}..{maximum}.')
    return value


def _optional_bool(raw: Mapping[str, Any], key: str, *, default: bool = False) -> bool:
    """Проверить необязательный булев флаг payload без неявного приведения."""
    if key not in raw:
        return default
    value = raw[key]
    if not isinstance(value, bool):
        raise ValueError(f'Параметр payload {key} должен быть булевым.')
    return value


@dataclass(frozen=True, slots=True)
class TriggerPayload:
    """Нормализованный payload триггера.

    Attributes:
        agent_id: Агент для `agent_prompt`.
        prompt_template: Шаблон промпта.
        attached_skill_slugs: Пользовательские скиллы, приложенные к запуску.
        conversation_mode: `dedicated` (стабильный разговор триггера) или `new`.
        webhook_enabled: Явное разрешение владельца на запуск триггера через webhook.
        title: Название исследования для `research_digest`.
        question_template: Шаблон вопроса исследования.
        stale_days: Порог устаревания для событийного триггера.
        min_completed: Минимальное число завершённых запусков для события.
    """

    agent_id: str = ''
    prompt_template: str = ''
    attached_skill_slugs: tuple[str, ...] = ()
    conversation_mode: str = 'dedicated'
    webhook_enabled: bool = False
    title: str = ''
    question_template: str = ''
    stale_days: int | None = None
    min_completed: int | None = None

    @classmethod
    def parse(
        cls,
        kind: TriggerKind | str,
        raw: Mapping[str, Any] | None,
        *,
        schedule_type: TriggerScheduleType | str = TriggerScheduleType.CRON,
    ) -> TriggerPayload:
        """Проверить и нормализовать payload по виду и типу расписания.

        Raises:
            ValueError: Неизвестный вид, лишний/недостающий параметр или неверный тип.
        """
        kind_value = str(kind)
        schedule_value = str(schedule_type)
        if kind_value not in _KIND_KEYS:
            raise ValueError(f'Неизвестный вид триггера: {kind_value}.')
        data = dict(raw or {})
        allowed = _KIND_KEYS[kind_value]
        if schedule_value == TriggerScheduleType.EVENT.value:
            allowed = allowed | _COMMON_EVENT_KEYS
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise ValueError(f'Параметр payload не поддерживается: {unknown[0]}.')
        stale_days, min_completed = _event_extras(data, kind=kind_value, schedule_type=schedule_value)
        if kind_value == TriggerKind.AGENT_PROMPT.value:
            agent_id = _require_str(data, 'agent_id', max_length=MAX_AGENT_ID_CHARS)
            prompt_template = validate_template(
                _require_str(data, 'prompt_template', max_length=MAX_PROMPT_TEMPLATE_CHARS)
            )
            mode = data.get('conversation_mode', 'dedicated')
            if mode not in {'dedicated', 'new'}:
                raise ValueError('Параметр payload conversation_mode должен быть dedicated или new.')
            return cls(
                agent_id=agent_id,
                prompt_template=prompt_template,
                attached_skill_slugs=_validate_slugs(data),
                conversation_mode=str(mode),
                webhook_enabled=_optional_bool(data, 'webhook_enabled', default=False),
                stale_days=stale_days,
                min_completed=min_completed,
            )
        if kind_value == TriggerKind.RESEARCH_DIGEST.value:
            title = _require_str(data, 'title', max_length=MAX_TITLE_CHARS)
            question_raw = data.get('question_template') or data.get('prompt_template')
            if not isinstance(question_raw, str):
                raise ValueError('Параметр payload question_template обязателен.')
            question = validate_template(
                _require_str(
                    {'question_template': question_raw}, 'question_template', max_length=MAX_PROMPT_TEMPLATE_CHARS
                ),
                field_name='question_template',
            )
            return cls(
                title=title,
                question_template=question,
                stale_days=stale_days,
                min_completed=min_completed,
            )
        return cls(stale_days=stale_days, min_completed=min_completed)

    def to_dict(self) -> dict[str, Any]:
        """Вернуть JSON-совместимое представление для `payload_json`."""
        if self.agent_id:
            result: dict[str, Any] = {
                'agent_id': self.agent_id,
                'prompt_template': self.prompt_template,
                'attached_skill_slugs': list(self.attached_skill_slugs),
                'conversation_mode': self.conversation_mode,
            }
            if self.webhook_enabled:
                result['webhook_enabled'] = True
            if self.stale_days is not None:
                result['stale_days'] = self.stale_days
            if self.min_completed is not None:
                result['min_completed'] = self.min_completed
            return result
        if self.title:
            result = {'title': self.title, 'question_template': self.question_template}
            if self.stale_days is not None:
                result['stale_days'] = self.stale_days
            if self.min_completed is not None:
                result['min_completed'] = self.min_completed
            return result
        result = {}
        if self.stale_days is not None:
            result['stale_days'] = self.stale_days
        if self.min_completed is not None:
            result['min_completed'] = self.min_completed
        return result


def validate_trigger_payload(
    kind: TriggerKind | str,
    raw: Mapping[str, Any] | None,
    *,
    schedule_type: TriggerScheduleType | str,
) -> dict[str, Any]:
    """Проверить payload и вернуть нормализованный словарь для хранения."""
    return TriggerPayload.parse(kind, raw, schedule_type=schedule_type).to_dict()


@dataclass(frozen=True, slots=True)
class UserTrigger:
    """Пользовательский триггер (конфигурация и состояние расписания)."""

    trigger_id: str
    user_id: str
    name: str
    kind: TriggerKind
    schedule_type: TriggerScheduleType
    cron_expr: str | None = None
    timezone: str = 'UTC'
    interval_seconds: int | None = None
    event_type: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)
    enabled: bool = True
    max_runs_per_day: int = DEFAULT_MAX_RUNS_PER_DAY
    next_fire_at: datetime | None = None
    last_fired_at: datetime | None = None
    last_status: str | None = None
    consecutive_failures: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        """Проверить базовые инварианты записи."""
        for field_name in ('trigger_id', 'user_id', 'name'):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f'Триггер: пустое поле {field_name}.')
        if self.consecutive_failures < 0:
            raise ValueError('Триггер: число ошибок не может быть отрицательным.')
        if not 1 <= self.max_runs_per_day <= MAX_RUNS_PER_DAY_LIMIT:
            raise ValueError(f'Триггер: max_runs_per_day должен быть в диапазоне 1..{MAX_RUNS_PER_DAY_LIMIT}.')


@dataclass(frozen=True, slots=True)
class TriggerRun:
    """Одна попытка срабатывания триггера."""

    trigger_run_id: str
    trigger_id: str
    user_id: str
    scheduled_for: datetime
    run_id: str | None = None
    status: TriggerRunStatus = TriggerRunStatus.STARTED
    error_code: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        """Проверить ключевые поля записи."""
        for field_name in ('trigger_run_id', 'trigger_id', 'user_id'):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f'Срабатывание: пустое поле {field_name}.')
        if self.status.value not in TRIGGER_RUN_STATUSES:
            raise ValueError(f'Срабатывание: неизвестный статус {self.status!r}.')


@dataclass(frozen=True, slots=True)
class TriggerRunSync:
    """Кандидат на синхронизацию статуса срабатывания с `app.runs`."""

    trigger_run_id: str
    trigger_id: str
    user_id: str
    run_id: str
    run_status: str
    current_status: str
    scheduled_for: datetime


@dataclass(frozen=True, slots=True)
class TriggerFireState:
    """Состояние триггера после записи результата срабатывания."""

    trigger_id: str
    user_id: str
    consecutive_failures: int
    enabled: bool


class WebhookReservationKind(StrEnum):
    """Исход атомарного резервирования входящего webhook-события."""

    NOT_FOUND = 'not_found'
    INELIGIBLE = 'ineligible'
    DISPATCH = 'dispatch'
    DUPLICATE = 'duplicate'
    IN_PROGRESS = 'in_progress'
    BUDGET_EXHAUSTED = 'budget_exhausted'


@dataclass(frozen=True, slots=True)
class WebhookReservation:
    """Результат транзакционного резервирования webhook-срабатывания."""

    kind: WebhookReservationKind
    trigger: UserTrigger | None = None
    run: TriggerRun | None = None
    skip_recorded: bool = False
    local_date: str | None = None


def new_trigger_id() -> str:
    """Сгенерировать серверный идентификатор триггера."""
    return f'trg_{uuid4().hex}'


def new_trigger_run_id() -> str:
    """Сгенерировать идентификатор срабатывания."""
    return f'trun_{uuid4().hex}'


def webhook_budget_skip_run_id(trigger_id: str, local_date: str) -> str:
    """Детерминированный `trigger_run_id` пропуска webhook по квоте на локальный день."""
    digest = hashlib.sha256(f'{trigger_id}:budget:{local_date}'.encode()).hexdigest()
    return f'trun_skip_{digest[:32]}'


def utc_now() -> datetime:
    """Текущее время в UTC (единая точка для генераторов по умолчанию)."""
    return datetime.now(tz=UTC)


def local_day_bounds(now: datetime, timezone: str) -> tuple[datetime, datetime]:
    """Вернуть UTC-границы локального дня; ошибка пояса — `ValueError`."""
    try:
        return _schedule_day_bounds(now, timezone)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc


def normalize_timezone(name: str) -> str:
    """Проверить и вернуть каноническую строку часового пояса."""
    return validate_timezone(name).key
