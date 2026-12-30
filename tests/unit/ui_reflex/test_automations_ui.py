"""Тесты секции «Автоматизации» в настройках: CRUD, расписания, вебхуки, ошибки и рендер."""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from src.application.errors import ForbiddenError, InvalidCommandError, NotFoundError
from src.application.triggers import (
    CreateTriggerCommand,
    ListTriggersCommand,
    ToggleTriggerCommand,
    TriggerView,
    UpdateTriggerCommand,
)
from src.ui_reflex.i18n import resolve, translate_error
from src.ui_reflex.workspace.automations_state import AutomationsState
from src.ui_reflex.workspace.components.settings import (
    SETTINGS_ANCHOR_AUTOMATIONS,
    _automation_form_dialog,
    _automation_row,
    _automations_section,
    _settings_content,
)
from src.ui_reflex.workspace.sections.automations import (
    MAX_TRIGGERS_PER_USER,
    automation_row,
    build_schedule_from_form,
    delete_automation,
    load_automations,
    open_edit_automation,
    parse_schedule_to_form,
    save_automation,
    toggle_automation,
)

_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')
_NOW = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)


def _state(*, locale: str = 'ru') -> AutomationsState:
    """Создать изолированный экземпляр `AutomationsState` для юнит-теста."""
    state = AutomationsState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах
    state.locale = locale
    return state


def _trigger(trigger_id: str = 'trig-1', **overrides: Any) -> TriggerView:
    """Собрать прикладной `TriggerView` с разумными дефолтами."""
    kind = str(overrides.get('kind', 'research_digest'))
    payload = overrides.get('payload')
    if payload is None:
        if kind == 'research_digest':
            payload = {'title': 'Обзор рынка', 'question_template': 'Тренды на {date}'}
        elif kind == 'agent_prompt':
            payload = {
                'agent_id': 'assistant',
                'prompt_template': 'Напомни цели на {date}',
                'conversation_mode': 'dedicated',
            }
        else:
            payload = {}
    return TriggerView(
        trigger_id=trigger_id,
        name=str(overrides.get('name', 'Утренний дайджест')),
        kind=kind,
        schedule_type=str(overrides.get('schedule_type', 'cron')),
        cron_expr=overrides.get('cron_expr', '30 8 * * 1-5'),
        timezone=str(overrides.get('timezone', 'Europe/Moscow')),
        interval_seconds=overrides.get('interval_seconds'),
        event_type=overrides.get('event_type'),
        payload=dict(payload),
        enabled=bool(overrides.get('enabled', True)),
        max_runs_per_day=int(overrides.get('max_runs_per_day', 4)),
        next_fire_at=overrides.get('next_fire_at', _NOW + timedelta(hours=1)),
        last_fired_at=overrides.get('last_fired_at', _NOW - timedelta(days=1)),
        last_status=overrides.get('last_status', 'completed'),
        consecutive_failures=int(overrides.get('consecutive_failures', 0)),
        created_at=_NOW - timedelta(days=7),
        updated_at=_NOW,
    )


class _FakeTriggerService:
    """Управляемая заглушка `UserTriggerService` с записью вызовов и владением."""

    def __init__(self, items: tuple[TriggerView, ...] = ()) -> None:
        self.items: dict[str, TriggerView] = {item.trigger_id: item for item in items}
        self.calls: list[tuple[str, Any]] = []
        self.fail_on: dict[str, Exception] = {}

    async def list(self, command: ListTriggersCommand) -> tuple[TriggerView, ...]:
        self.calls.append(('list', command))
        if 'list' in self.fail_on:
            raise self.fail_on['list']
        return tuple(self.items.values())

    async def get(self, *, user_id: str, trigger_id: str) -> TriggerView:
        self.calls.append(('get', (user_id, trigger_id)))
        if 'get' in self.fail_on:
            raise self.fail_on['get']
        if trigger_id not in self.items:
            raise NotFoundError(f'Trigger {trigger_id} not found')
        return self.items[trigger_id]

    async def create(self, command: CreateTriggerCommand) -> TriggerView:
        self.calls.append(('create', command))
        if 'create' in self.fail_on:
            raise self.fail_on['create']
        created = _trigger(
            f'trig-new-{len(self.items) + 1}',
            name=command.name,
            kind=str(command.kind),
            schedule_type=str(command.schedule_type),
            cron_expr=command.cron_expr,
            timezone=command.timezone,
            interval_seconds=command.interval_seconds,
            event_type=command.event_type,
            payload=dict(command.payload),
            enabled=command.enabled,
            max_runs_per_day=command.max_runs_per_day,
        )
        self.items[created.trigger_id] = created
        return created

    async def update(self, command: UpdateTriggerCommand) -> TriggerView:
        self.calls.append(('update', command))
        if 'update' in self.fail_on:
            raise self.fail_on['update']
        if command.trigger_id not in self.items:
            raise NotFoundError(f'Trigger {command.trigger_id} not found')
        updated = _trigger(
            command.trigger_id,
            name=command.name,
            kind=str(command.kind),
            schedule_type=str(command.schedule_type),
            cron_expr=command.cron_expr,
            timezone=command.timezone,
            interval_seconds=command.interval_seconds,
            event_type=command.event_type,
            payload=dict(command.payload),
            enabled=command.enabled,
            max_runs_per_day=command.max_runs_per_day,
        )
        self.items[command.trigger_id] = updated
        return updated

    async def toggle(self, command: ToggleTriggerCommand) -> TriggerView:
        self.calls.append(('toggle', command))
        if 'toggle' in self.fail_on:
            raise self.fail_on['toggle']
        if command.trigger_id not in self.items:
            raise NotFoundError(f'Trigger {command.trigger_id} not found')
        current = self.items[command.trigger_id]
        toggled = _trigger(
            command.trigger_id,
            name=current.name,
            kind=current.kind,
            schedule_type=current.schedule_type,
            cron_expr=current.cron_expr,
            timezone=current.timezone,
            interval_seconds=current.interval_seconds,
            event_type=current.event_type,
            payload=dict(current.payload),
            enabled=command.enabled,
            max_runs_per_day=current.max_runs_per_day,
        )
        self.items[command.trigger_id] = toggled
        return toggled

    async def delete(self, *, user_id: str, trigger_id: str) -> bool:
        self.calls.append(('delete', (user_id, trigger_id)))
        if 'delete' in self.fail_on:
            raise self.fail_on['delete']
        if trigger_id not in self.items:
            raise NotFoundError(f'Trigger {trigger_id} not found')
        self.items.pop(trigger_id, None)
        return True


def _container(service: Any) -> Any:
    """Контейнер-заглушка с `trigger_service`."""
    return SimpleNamespace(trigger_service=service)


async def _noop_reload() -> None:
    """Пустой reload для unit-тестов без повторного запроса."""


def _markup(component: Any) -> str:
    """Плоское представление render-дерева компонента."""
    chunks: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            chunks.append(node)
        else:
            expr = getattr(node, '_js_expr', None)
            chunks.append(str(expr) if expr is not None else str(node))

    walk(component.render())
    return _UNICODE_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), '\n'.join(chunks))


def _find_nodes(node: Any, predicate: Any) -> list[dict[str, Any]]:
    """Собрать все узлы render-дерева, удовлетворяющие предикату."""
    found: list[dict[str, Any]] = []

    def walk(current: Any) -> None:
        if isinstance(current, dict):
            if predicate(current):
                found.append(current)
            for value in current.values():
                walk(value)
        elif isinstance(current, (list, tuple)):
            for value in current:
                walk(value)

    walk(node)
    return found


def test_automation_row_projects_kinds_schedules_statuses_paused_and_webhook() -> None:
    """Проекция строки покрывает все типы, статусы, пустой next на паузе и путь вебхука."""
    digest = _trigger('t1', kind='research_digest', last_status='completed', consecutive_failures=0)
    reminder = _trigger(
        't2',
        kind='agent_prompt',
        schedule_type='interval',
        cron_expr=None,
        interval_seconds=7_200,
        timezone='UTC',
        payload={
            'agent_id': 'assistant',
            'prompt_template': 'SECRET_PROMPT_TEXT',
            'webhook_enabled': True,
        },
        enabled=False,
        last_status='skipped_budget',
        consecutive_failures=3,
    )
    event_trigger = _trigger(
        't3',
        kind='skill_curation',
        schedule_type='event',
        cron_expr=None,
        event_type='run.completed_batch',
        timezone='Europe/Berlin',
        next_fire_at=None,
        last_status='failed',
    )

    row_digest_ru = automation_row(digest, locale='ru')
    assert row_digest_ru['kind_label'] == resolve('settings.auto_kind_digest', 'ru')
    assert row_digest_ru['enabled_tone'] == 'success'
    assert row_digest_ru['last_status_label'] == resolve('settings.auto_run_completed', 'ru')
    assert row_digest_ru['last_status_tone'] == 'success'
    assert row_digest_ru['next_fire_at_iso'].endswith('Z') or '+' in row_digest_ru['next_fire_at_iso']
    assert row_digest_ru['webhook_enabled'] == '0'
    assert row_digest_ru['webhook_path'] == ''
    assert resolve('settings.auto_freq_weekdays', 'ru') in row_digest_ru['schedule_label']
    assert '08:30' in row_digest_ru['schedule_label']

    row_rem_en = automation_row(reminder, locale='en')
    assert row_rem_en['kind_label'] == resolve('settings.auto_kind_reminder', 'en')
    assert row_rem_en['enabled'] == '0'
    assert row_rem_en['enabled_label'] == resolve('settings.auto_paused', 'en')
    # На паузе `next_fire_at` не показывается, даже если в модели осталась старая дата.
    assert row_rem_en['next_fire_at_iso'] == ''
    assert row_rem_en['last_status_label'] == resolve('settings.auto_run_budget', 'en')
    assert row_rem_en['last_status_tone'] == 'warning'
    assert row_rem_en['webhook_enabled'] == '1'
    assert row_rem_en['webhook_path'] == '/api/v1/webhooks/triggers/t2'
    assert '3' in row_rem_en['failures_label']
    assert 'SECRET_PROMPT_TEXT' not in str(row_rem_en)

    row_ev_ru = automation_row(event_trigger, locale='ru')
    assert row_ev_ru['kind_label'] == resolve('settings.auto_kind_skill', 'ru')
    assert resolve('settings.auto_ev_batch', 'ru') in row_ev_ru['schedule_label']
    assert row_ev_ru['last_status_tone'] == 'danger'
    assert row_ev_ru['next_fire_at_iso'] == ''


@pytest.mark.parametrize(
    ('status', 'expected_key', 'expected_tone'),
    [
        ('started', 'settings.auto_run_started', 'accent'),
        ('completed', 'settings.auto_run_completed', 'success'),
        ('failed', 'settings.auto_run_failed', 'danger'),
        ('awaiting_decision', 'settings.auto_run_awaiting', 'warning'),
        ('skipped_budget', 'settings.auto_run_budget', 'warning'),
        ('skipped_paused', 'settings.auto_run_paused', 'neutral'),
        ('deferred', 'settings.auto_run_deferred', 'warning'),
    ],
)
def test_automation_row_maps_every_trigger_run_status(status: str, expected_key: str, expected_tone: str) -> None:
    """Каждый `TriggerRunStatus` получает локализованную подпись и контрастный тон."""
    row = automation_row(_trigger('t-status', last_status=status), locale='en')
    assert row['last_status_label'] == resolve(expected_key, 'en')
    assert row['last_status_tone'] == expected_tone


async def test_load_handles_unavailable_service_limit_and_errors() -> None:
    """Отсутствующий `trigger_service`, сбой чтения и предел 50 обрабатываются честно."""
    state = _state(locale='ru')
    await load_automations(state, _container(None), user_id='usr-1')
    assert state.automations_unavailable is True
    assert state.automations_load_failed is False
    assert state.automations == []
    assert state.can_create is False

    # Сбой первичного чтения ставит `automations_load_failed` и блокирует создание.
    state.automations = [{'trigger_id': 'stale'}]
    failing = _FakeTriggerService()
    failing.fail_on['list'] = RuntimeError('db offline')
    await load_automations(state, _container(failing), user_id='usr-1')
    assert state.automations_unavailable is False
    assert state.automations_load_failed is True
    assert state.automations == []
    assert state.can_create is False
    assert state.automations_notice == resolve('settings.auto_load_err', 'ru')
    assert state.automations_notice_kind == 'error'

    # Сбой повторного reload после мутации (`keep_notice=True`) не затирает итог и строки.
    state.automations = [{'trigger_id': 'kept'}]
    state.automations_notice = resolve('settings.auto_created', 'ru')
    state.automations_notice_kind = 'success'
    await load_automations(state, _container(failing), user_id='usr-1', keep_notice=True)
    assert state.automations_load_failed is True
    assert state.can_create is False
    assert state.automations == [{'trigger_id': 'kept'}]
    assert state.automations_notice == resolve('settings.auto_created', 'ru')

    # Предел MAX_TRIGGERS_PER_USER блокирует создание и объясняет причину.
    full = _FakeTriggerService(tuple(_trigger(f't-{idx}') for idx in range(MAX_TRIGGERS_PER_USER)))
    await load_automations(state, _container(full), user_id='usr-1')
    assert state.automations_load_failed is False
    assert state.automations_limit_reached is True
    assert state.can_create is False
    assert state.automations_notice == resolve('settings.auto_limit', 'ru', limit=MAX_TRIGGERS_PER_USER)


async def test_create_digest_with_no_payload_logs(caplog: pytest.LogCaptureFixture) -> None:
    """Создание дайджеста передаёт корректный `CreateTriggerCommand` и не логирует payload."""
    service = _FakeTriggerService()
    container = _container(service)
    state = _state(locale='ru')
    state.open_create_dialog()
    state.set_form_name('Утренний дайджест')
    state.set_form_kind('research_digest')
    state.set_form_digest_title('Секретный заголовок исследования')
    state.set_form_question_template('Секретный вопрос на {date}')
    state.set_form_frequency_mode('weekdays')
    state.set_form_time_hhmm('08:30')
    state.set_form_timezone('Europe/Moscow')
    state.set_form_max_runs_per_day('6')

    with caplog.at_level(logging.DEBUG):
        await save_automation(
            state,
            container,
            user_id='usr-a',
            reload=lambda: load_automations(state, container, user_id='usr-a', keep_notice=True),
        )

    assert state.dialog_open is False
    assert state.automations_notice == resolve('settings.auto_created', 'ru')
    assert state.automations_notice_kind == 'success'
    create_cmd = service.calls[0][1]
    assert isinstance(create_cmd, CreateTriggerCommand)
    assert create_cmd.user_id == 'usr-a'
    assert create_cmd.kind == 'research_digest'
    assert create_cmd.schedule_type == 'cron'
    assert create_cmd.cron_expr == '30 8 * * 1-5'
    assert create_cmd.timezone == 'Europe/Moscow'
    assert create_cmd.max_runs_per_day == 6
    assert create_cmd.payload == {
        'title': 'Секретный заголовок исследования',
        'question_template': 'Секретный вопрос на {date}',
    }
    assert 'Секретный вопрос' not in caplog.text
    assert 'Секретный заголовок' not in caplog.text


async def test_create_reminder_with_and_without_webhook_opt_in() -> None:
    """Напоминание включает `webhook_enabled: True` только при явном opt-in."""
    service = _FakeTriggerService()
    container = _container(service)
    state = _state(locale='ru')

    state.open_create_dialog()
    state.set_form_name('Напоминание о целях')
    state.set_form_kind('agent_prompt')
    state.set_form_prompt_template('Напомни цели на {date}')
    state.set_form_conversation_mode('new')
    state.set_form_webhook_enabled(True)
    state.set_form_frequency_mode('interval')
    state.set_form_interval_value('2')
    state.set_form_interval_unit('hours')
    state.set_form_timezone('UTC')

    await save_automation(state, container, user_id='usr-a', reload=_noop_reload)
    rem_cmd = service.calls[-1][1]
    assert isinstance(rem_cmd, CreateTriggerCommand)
    assert rem_cmd.schedule_type == 'interval'
    assert rem_cmd.interval_seconds == 7_200
    assert rem_cmd.payload == {
        'agent_id': 'assistant',
        'prompt_template': 'Напомни цели на {date}',
        'conversation_mode': 'new',
        'webhook_enabled': True,
    }

    state.open_create_dialog()
    state.set_form_name('Обычное напоминание')
    state.set_form_kind('agent_prompt')
    state.set_form_prompt_template('Проверка статуса')
    state.set_form_webhook_enabled(False)
    await save_automation(state, container, user_id='usr-a', reload=_noop_reload)
    plain_cmd = service.calls[-1][1]
    assert 'webhook_enabled' not in plain_cmd.payload


async def test_edit_paused_trigger_preserves_kind_enabled_and_hidden_payload_fields() -> None:
    """Правка триггера на паузе передаёт `kind` и `enabled=False` и не теряет скрытые поля."""
    existing = _trigger(
        'trig-ev',
        name='Напоминание по событию',
        kind='agent_prompt',
        schedule_type='event',
        cron_expr=None,
        event_type='run.completed_batch',
        timezone='Europe/Berlin',
        enabled=False,
        payload={
            'agent_id': 'support_assistant',
            'prompt_template': 'Старый промпт',
            'conversation_mode': 'new',
            'attached_skill_slugs': ['weekly-review'],
            'min_completed': 3,
            'webhook_enabled': True,
        },
    )
    service = _FakeTriggerService((existing,))
    container = _container(service)
    state = _state(locale='ru')

    await open_edit_automation(state, container, user_id='usr-1', trigger_id='trig-ev')
    assert state.dialog_open is True
    assert state.is_editing is True
    assert state.form_kind == 'agent_prompt'
    assert state.form_frequency_mode == 'event'
    assert state.form_event_type == 'run.completed_batch'
    assert state.form_webhook_enabled is True
    assert state.editing_webhook_path == '/api/v1/webhooks/triggers/trig-ev'

    # При редактировании тип менять нельзя.
    state.set_form_kind('research_digest')
    assert state.form_kind == 'agent_prompt'

    state.set_form_prompt_template('Новый промпт на {date}')
    await save_automation(state, container, user_id='usr-1', reload=_noop_reload)
    upd_cmd = service.calls[-1][1]
    assert isinstance(upd_cmd, UpdateTriggerCommand)
    assert upd_cmd.trigger_id == 'trig-ev'
    assert upd_cmd.kind == 'agent_prompt'
    assert upd_cmd.enabled is False
    assert service.items['trig-ev'].enabled is False
    assert upd_cmd.schedule_type == 'event'
    assert upd_cmd.event_type == 'run.completed_batch'
    assert upd_cmd.payload == {
        'agent_id': 'support_assistant',
        'prompt_template': 'Новый промпт на {date}',
        'conversation_mode': 'new',
        'attached_skill_slugs': ['weekly-review'],
        'webhook_enabled': True,
        'min_completed': 3,
    }


async def test_toggle_and_delete_automation_and_not_found_reload() -> None:
    """Переключение, удаление и NotFound-ошибки синхронизируют состояние и список."""
    existing = _trigger('trig-1', enabled=True)
    service = _FakeTriggerService((existing,))
    container = _container(service)
    state = _state(locale='en')

    await toggle_automation(
        state,
        container,
        user_id='usr-1',
        trigger_id='trig-1',
        enabled=False,
        reload=_noop_reload,
    )
    assert state.automations_notice == resolve('settings.auto_paused_ok', 'en')
    assert service.items['trig-1'].enabled is False

    await toggle_automation(
        state,
        container,
        user_id='usr-1',
        trigger_id='trig-1',
        enabled=True,
        reload=_noop_reload,
    )
    assert state.automations_notice == resolve('settings.auto_enabled', 'en')
    assert service.items['trig-1'].enabled is True

    # Если удаляемый триггер был открыт в диалоге, диалог закрывается.
    state.editing_trigger_id = 'trig-1'
    state.dialog_open = True
    await delete_automation(state, container, user_id='usr-1', trigger_id='trig-1', reload=_noop_reload)
    assert state.dialog_open is False
    assert state.editing_trigger_id == ''
    assert state.automations_notice == resolve('settings.auto_deleted', 'en')
    assert 'trig-1' not in service.items

    # NotFound при toggle/delete/open_edit запускает reload, убирая устаревшую строку.
    reloads = 0

    async def _count_reload() -> None:
        nonlocal reloads
        reloads += 1

    await toggle_automation(
        state,
        container,
        user_id='usr-1',
        trigger_id='missing',
        enabled=True,
        reload=_count_reload,
    )
    await delete_automation(state, container, user_id='usr-1', trigger_id='missing', reload=_count_reload)
    await open_edit_automation(state, container, user_id='usr-1', trigger_id='missing', reload=_count_reload)
    assert reloads == 3


def test_schedule_roundtrip_and_client_validation_guards() -> None:
    """Парсинг и сборка расписаний валидируют пресеты, cron, интервал, пояс и лимит."""
    daily = parse_schedule_to_form(_trigger('d', cron_expr='15 7 * * *'))
    assert daily['frequency_mode'] == 'daily'
    assert daily['time_hhmm'] == '07:15'

    weekly = parse_schedule_to_form(_trigger('w', cron_expr='0 10 * * 5'))
    assert weekly['frequency_mode'] == 'weekly'
    assert weekly['weekday'] == '5'

    custom = parse_schedule_to_form(_trigger('c', cron_expr='*/30 * * * *'))
    assert custom['frequency_mode'] == 'cron'
    assert custom['cron_expr'] == '*/30 * * * *'

    state = _state(locale='en')
    state.set_form_timezone('Mars/Olympus')
    bad_tz, err_tz = build_schedule_from_form(state, locale='en')
    assert bad_tz is None
    assert err_tz == resolve('settings.auto_err_tz', 'en')

    state.set_form_timezone('UTC')
    state.set_form_frequency_mode('interval')
    state.set_form_interval_value('10')
    state.set_form_interval_unit('minutes')
    bad_int, err_int = build_schedule_from_form(state, locale='en')
    assert bad_int is None
    assert err_int == resolve('settings.auto_err_int', 'en')

    state.set_form_frequency_mode('daily')
    state.set_form_max_runs_per_day('200')
    bad_runs, err_runs = build_schedule_from_form(state, locale='en')
    assert bad_runs is None
    assert err_runs == resolve('settings.auto_err_runs', 'en')


async def test_server_errors_and_unknown_outcome_map_safely() -> None:
    """Серверные ошибки переводятся безопасно, а сбой мутации сообщает о неизвестном исходе."""
    service = _FakeTriggerService()
    service.fail_on['create'] = InvalidCommandError('raw internal detail', details={'reason': 'invalid_payload'})
    container = _container(service)
    state = _state(locale='ru')
    state.open_create_dialog()
    state.set_form_name('Дайджест')
    state.set_form_digest_title('Заголовок')
    state.set_form_question_template('Плохая подстановка {secret}')

    await save_automation(state, container, user_id='usr-1', reload=_noop_reload)
    assert state.dialog_open is True
    assert state.form_error == resolve('settings.auto_err_payload', 'ru')
    assert 'raw internal detail' not in state.form_error

    # Неизвестное исключение на create/toggle сообщает о неизвестном исходе операции.
    service.fail_on['create'] = RuntimeError('connection reset')
    await save_automation(state, container, user_id='usr-1', reload=_noop_reload)
    assert state.form_error == resolve('errors.unknown_outcome', 'ru')

    service.fail_on['toggle'] = ForbiddenError('internal owner id usr-secret')
    await toggle_automation(state, container, user_id='usr-1', trigger_id='t-x', enabled=True, reload=_noop_reload)
    assert state.automations_notice == translate_error('forbidden', 'ru')
    assert 'usr-secret' not in state.automations_notice


async def test_event_handlers_enforce_principal_busy_guard_and_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Обработчики не обращаются к контейнеру без principal/при busy и сбрасываются при logout."""
    called = False

    def _forbidden_container() -> Any:
        nonlocal called
        called = True
        raise AssertionError('get_app_container must not be called')

    async def _no_principal(_state: Any) -> str | None:
        return None

    monkeypatch.setattr('src.ui_reflex.workspace.automations_state.get_app_container', _forbidden_container)
    monkeypatch.setattr('src.ui_reflex.workspace.automations_state.ensure_principal', _no_principal)

    state = _state()
    async for _ in state.save_automation():
        pass
    async for _ in state.toggle_automation('t-1', True):
        pass
    async for _ in state.delete_automation('t-1'):
        pass
    async for _ in state.open_edit_dialog('t-1'):
        pass
    assert called is False

    # Busy guard отсекает повторный клик до `ensure_principal`.
    state.automations_busy = True
    async for _ in state.save_automation():
        pass
    assert called is False

    # `reset_content()` и `clear_notice()` полностью очищают данные и диалог.
    state.automations = [{'trigger_id': 't-1'}]
    state.automations_load_failed = True
    state.dialog_open = True
    state.editing_trigger_id = 't-1'
    state.form_prompt_template = 'private prompt'
    state._editing_skill_slugs = ['my-skill']
    state.automations_notice = 'notice'
    state.clear_notice()
    assert state.automations_notice == ''
    assert state.dialog_open is False

    state.dialog_open = True
    state.reset_content()
    assert state.automations == []
    assert state.automations_load_failed is False
    assert state.editing_trigger_id == ''
    assert state.form_prompt_template == ''
    assert state._editing_skill_slugs == []
    assert state.automations_busy is False


def test_components_render_settings_integration_keyed_row_confirm_dialog_and_segmented_disabled() -> None:
    """Рендер секции держит якорь, стабильный `key`, confirm-диалог, вебхук-путь и `disabled` в props."""
    settings_markup = _markup(_settings_content())
    assert f'"data-settings-nav":"{SETTINGS_ANCHOR_AUTOMATIONS}"' in settings_markup
    assert f'id:"{SETTINGS_ANCHOR_AUTOMATIONS}"' in settings_markup
    assert f'to:"#{SETTINGS_ANCHOR_AUTOMATIONS}"' in settings_markup

    section_markup = _markup(_automations_section())
    assert '"data-action":"delete-automation-confirm"' in section_markup
    assert 'settings.auto_del_title' in section_markup
    assert '"data-automations-unavailable":"true"' in section_markup
    assert '"data-action":"webhook-opt-in"' in section_markup
    assert '"data-copy-webhook-path":"true"' in section_markup

    row = _automation_row(automation_row(_trigger('trig-stable'), locale='ru'))
    assert row.key == 'trig-stable'

    # Структурная проверка: `disabled` на `SegmentedControl.Root` в props, а не в css.
    dialog_tree = _automation_form_dialog().render()
    segmented_nodes = _find_nodes(
        dialog_tree,
        lambda node: isinstance(node.get('name'), str) and 'SegmentedControl.Root' in node['name'],
    )
    assert segmented_nodes, 'ожидается хотя бы один rx.segmented_control.root в диалоге'
    for node in segmented_nodes:
        props_list = node.get('props') or []
        props_str = '\n'.join(str(p) for p in props_list)
        assert 'disabled:' in props_str
        for prop in props_list:
            text = str(prop)
            if text.startswith('css:'):
                assert 'disabled' not in text
