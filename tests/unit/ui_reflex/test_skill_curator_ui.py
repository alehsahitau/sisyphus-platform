"""UI куратора скиллов: проекция, предложения, diff, правка и ручной запуск в памяти."""

from __future__ import annotations

import inspect
import json
from dataclasses import replace
from typing import Any, cast

import pytest
from reflex.istate.data import RouterData
from tests.unit.ui_reflex.memory_support import (
    NOW,
    USER,
    FakeMemoryFacade,
    make_container,
    make_skill_proposal_detail,
    make_skill_proposal_diff,
    make_skill_proposal_view,
)

from src.application.errors import NotFoundError, VersionConflictError
from src.application.memory_workspace.ui_queries import SkillCurationStatusView, SkillCuratorOverview
from src.application.skill_curator.dto import SkillCurationRequestResult, SkillFieldDiff
from src.application.triggers.dto import TriggerView
from src.application.user_skills.dto import UserSkillFields
from src.ui_reflex.projection import (
    skill_proposal_detail_view,
    skill_proposal_diff_rows,
    skill_proposal_row,
    skill_schedule_row,
)
from src.ui_reflex.workspace import derivations
from src.ui_reflex.workspace.components.memory_skill_proposals import (
    _filter_control,
    _proposal_detail_card,
    _proposal_edit_form,
    _proposal_row,
    _skill_curator_panel,
)
from src.ui_reflex.workspace.components.memory_skills import _skills_tab
from src.ui_reflex.workspace.memory_state import MemoryState
from src.ui_reflex.workspace.navigation import memory_route
from src.ui_reflex.workspace.sections import memory as memory_section, memory_skill_proposals as proposals_section
from src.ui_reflex.workspace.state import WorkspaceState

_OTHER_PROPOSAL = '11111111-1111-4111-8111-111111111111'


def _state(**fields: Any) -> MemoryState:
    state = MemoryState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]
    state.locale = 'ru'
    for name, value in fields.items():
        setattr(state, name, value)
    return state


def _raw(component: Any) -> str:
    """Полный JSON дерева рендера: проверка имён props/style-ключей."""
    return json.dumps(component.render(), default=str, ensure_ascii=False)


def _props(component: Any) -> str:
    """Все props дерева рендера, включая имена атрибутов."""
    chunks: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            chunks.extend(str(prop) for prop in node.get('props', []) or [])
            for key, value in node.items():
                if key != 'props':
                    walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            chunks.append(node)
        else:
            chunks.append(str(node))

    walk(component.render())
    return '\n'.join(chunks)


def _markup(component: Any) -> str:
    """Плоское дерево компонента: тексты ключей и data-* props."""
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
            expression = getattr(node, '_js_expr', None)
            chunks.append(str(expression) if expression is not None else str(node))

    walk(component.render())
    return '\n'.join(chunks)


# --- Проекция ---------------------------------------------------------------


def test_skill_proposal_row_localizes_status_auto_risk_and_sources() -> None:
    """Строка предложения показывает статус, auto-вердикт, риск и число источников."""
    view = make_skill_proposal_view(
        status='pending',
        auto_mode='allowed',
        auto_reason='risk_ok',
        risk_score=0.12,
        source_count=3,
    )

    row = skill_proposal_row(view, locale='ru')

    assert row['kind_label'] == 'Новый скилл'
    assert row['status_label'] == 'Ждёт решения'
    assert row['status_tone'] == 'warning'
    assert row['auto_label'] == 'Авто: разрешено'
    assert row['risk_label'] == 'Риск: 0.12'
    assert row['source_label'] == '3 источника'
    assert skill_proposal_row(make_skill_proposal_view(source_count=1), locale='ru')['source_label'] == '1 источник'
    assert skill_proposal_row(make_skill_proposal_view(source_count=5), locale='ru')['source_label'] == '5 источников'
    assert row['is_pending'] == '1'
    assert row['created_at_iso'] == '2026-11-20T10:00:00+00:00'


def test_skill_proposal_row_hides_unknown_error_code_behind_safe_text() -> None:
    """Неизвестный код ошибки не выводится сырой строкой."""
    view = make_skill_proposal_view(last_error_code='some_internal_code')

    row = skill_proposal_row(view, locale='ru')

    assert 'some_internal_code' not in row['last_error_label']
    assert row['last_error_label'].startswith('Последняя ошибка:')


def test_skill_proposal_detail_view_exposes_form_fields_and_missing_state() -> None:
    """Деталь даёт поля формы для правки и не скрывает отсутствие содержимого."""
    detail = make_skill_proposal_detail()
    shown = skill_proposal_detail_view(detail, locale='ru', preview_slug='meeting-plan')
    missing = skill_proposal_detail_view(make_skill_proposal_detail(content_missing=True), locale='en')

    assert shown['name'] == 'План встречи'
    assert 'Собери участников и цель' in shown['steps_text']
    assert shown['rationale'] == 'Повторяемая процедура из разговора.'
    assert shown['can_edit'] == '1'
    assert shown['content_missing'] == '0'
    assert shown['applied_mode_label'] == ''
    assert shown['slug_label'] == 'Slug: meeting-plan'

    assert missing['content_missing'] == '1'
    assert missing['can_edit'] == '0'
    assert missing['name'] == ''
    assert missing['rationale'] == ''


def test_skill_proposal_diff_rows_field_level_unified_and_truncation() -> None:
    """Diff показывает field-level изменения, unified-строки и явную обрезку."""
    diff = make_skill_proposal_diff(
        field_changes=(SkillFieldDiff(field='description', before='Старое', after='Новое'),),
        unified_diff='--- a\n+++ b\n@@ -1 +1 @@\n-Старое\n+Новое',
    )

    rows = skill_proposal_diff_rows(diff, locale='ru')
    kinds = [row['kind'] for row in rows]
    assert kinds[0] == 'field'
    assert rows[0]['field_label'] == 'Что делает'
    assert rows[0]['before'] == 'Старое'
    assert rows[0]['after'] == 'Новое'
    assert {'meta', 'removed', 'added'} <= set(kinds)
    assert all(len(row['row_id']) > 0 for row in rows)

    truncated = skill_proposal_diff_rows(diff, locale='ru', max_lines=2)
    assert truncated[-1]['kind'] == 'notice'
    assert 'Показаны первые 2 строк' in truncated[-1]['text']

    missing = skill_proposal_diff_rows(make_skill_proposal_diff(content_missing=True), locale='ru')
    assert missing == [
        {
            'row_id': '0',
            'kind': 'notice',
            'text': 'Содержимое предложения недоступно.',
            'field': '',
            'field_label': '',
            'before': '',
            'after': '',
        }
    ]


def test_skill_proposal_diff_clips_long_lines_and_keeps_notice() -> None:
    """Длинная строка diff обрезается с многоточием, а не раздувает состояние."""
    long_line = '+' + 'я' * 3000
    rows = skill_proposal_diff_rows(make_skill_proposal_diff(unified_diff=long_line), locale='ru')

    assert rows[0]['kind'] == 'added'
    assert len(rows[0]['text']) <= 2000
    assert rows[0]['text'].endswith('…')


def test_skill_schedule_row_summarizes_cron_and_interval() -> None:
    """Строка расписания показывает cron/интервал, время следующего запуска и ошибки."""
    base: dict[str, Any] = {
        'trigger_id': 'trig-1',
        'name': 'Обновление скиллов',
        'kind': 'skill_curation',
        'schedule_type': 'cron',
        'cron_expr': '0 3 * * 1',
        'timezone': 'UTC',
        'interval_seconds': None,
        'event_type': None,
        'payload': {},
        'enabled': True,
        'max_runs_per_day': 4,
        'next_fire_at': NOW,
        'last_fired_at': None,
        'last_status': None,
        'consecutive_failures': 0,
        'created_at': NOW,
        'updated_at': NOW,
    }
    cron_trigger = TriggerView(**base)
    cron = skill_schedule_row(cron_trigger, locale='ru')
    interval_trigger = replace(cron_trigger, schedule_type='interval', cron_expr=None, interval_seconds=7 * 86_400)
    interval = skill_schedule_row(interval_trigger, locale='ru')

    assert cron['schedule_label'] == 'Cron: 0 3 * * 1 (UTC)'
    assert cron['enabled'] == '1'
    assert cron['enabled_label'] == 'Включено'
    assert cron['next_fire_at_iso'] == '2026-11-20T10:00:00+00:00'
    assert cron['failures_label'] == ''
    assert skill_schedule_row(replace(cron_trigger, consecutive_failures=1), locale='ru')['failures_label'] == (
        '1 ошибка подряд'
    )
    assert skill_schedule_row(replace(cron_trigger, consecutive_failures=5), locale='ru')['failures_label'] == (
        '5 ошибок подряд'
    )

    assert interval['schedule_label'] == 'Каждые 7 дн. (UTC)'
    assert interval['interval_days'] == '7'


# --- Секция памяти: предложения и ручной запуск ----------------------------


async def test_section_load_overview_disabled_clears_proposals_without_status_call() -> None:
    """Выключенный куратор скиллов честно очищает предложения и не читает статус."""
    view = _state(memory_enabled=True, memory_skill_proposals=[{'proposal_id': 'old'}])
    facade = FakeMemoryFacade()
    facade.skill_overview = SkillCuratorOverview(
        memory_enabled=True,
        user_skills_enabled=True,
        skill_curator_enabled=False,
        skill_curator_schedule_days=30,
    )
    container = cast('Any', make_container(facade=facade))

    await proposals_section.load_skill_curator_overview(view, container, user_id=USER)

    assert view.memory_skill_curator_enabled is False
    assert view.memory_skill_proposals == []
    assert view.memory_skill_proposals_loaded is False
    assert all(name != 'skill_curation_status' for name, _ in facade.calls)
    assert view.memory_skill_curation_polling is False


async def test_section_load_overview_enabled_reads_settings_and_polls_active_job() -> None:
    """Включённый куратор показывает настройки, last curated и polling активной задачи."""
    view = _state(memory_enabled=True)
    facade = FakeMemoryFacade()
    facade.skill_settings = replace(facade.skill_settings, automode_enabled=True, curation_paused=False)
    facade.skill_curation_status_result = SkillCurationStatusView(
        job_id='job-9',
        status='running',
        trigger='manual',
        created_at=NOW,
        updated_at=NOW,
    )
    container = cast('Any', make_container(facade=facade))

    await proposals_section.load_skill_curator_overview(view, container, user_id=USER)

    assert view.memory_skill_curator_enabled is True
    assert view.memory_skill_automode_enabled is True
    assert view.memory_skill_last_curated_at_iso == '2026-11-20T10:00:00+00:00'
    assert view.memory_skill_curation_status == 'running'
    assert view.memory_skill_curation_polling is True
    assert view.memory_skill_curation_job_id == 'job-9'


async def test_section_load_proposals_filter_error_and_stale_selection() -> None:
    """Список фильтруется на сервере, ошибка безопасна, выбранное вне окна сбрасывается."""
    view = _state(
        memory_enabled=True,
        memory_skill_curator_enabled=True,
        memory_skill_proposal_filter='pending',
        memory_skill_proposal_id='prop-old',
        memory_skill_proposal_detail={'proposal_id': 'prop-old'},
    )
    facade = FakeMemoryFacade()
    facade.skill_proposals = [make_skill_proposal_view('prop-1', status='pending')]
    facade.skill_proposal_details['prop-1'] = make_skill_proposal_detail(make_skill_proposal_view('prop-1'))
    container = cast('Any', make_container(facade=facade))

    await proposals_section.load_skill_proposals(view, container, user_id=USER)

    assert [item['proposal_id'] for item in view.memory_skill_proposals] == ['prop-1']
    assert facade.calls[-1][1]['status'] == 'pending'
    assert view.memory_skill_proposal_id == ''

    facade.failures['list_skill_proposals'] = RuntimeError('db down')
    await proposals_section.load_skill_proposals(view, container, user_id=USER)
    assert view.memory_skill_proposals == []
    assert view.memory_skill_proposals_loaded is False
    assert view.memory_notice == 'Не удалось прочитать предложения куратора.'
    assert view.memory_notice_kind == 'error'


async def test_section_select_proposal_loads_detail_diff_and_hides_foreign() -> None:
    """Выбор предложения грузит detail+diff; чужой id даёт единый безопасный отказ."""
    view = _state(memory_enabled=True, memory_skill_curator_enabled=True)
    facade = FakeMemoryFacade()
    row = make_skill_proposal_view('prop-1')
    facade.skill_proposals = [row]
    facade.skill_proposal_details['prop-1'] = make_skill_proposal_detail(row)
    facade.skill_proposal_diffs['prop-1'] = make_skill_proposal_diff(
        'prop-1',
        field_changes=(SkillFieldDiff(field='name', before='', after='План встречи'),),
        unified_diff='+План встречи',
    )
    container = cast('Any', make_container(facade=facade))

    await proposals_section.select_skill_proposal(view, container, user_id=USER, proposal_id='prop-1')
    assert view.memory_skill_proposal_id == 'prop-1'
    assert view.memory_skill_proposal_detail['name'] == 'План встречи'
    assert [item['kind'] for item in view.memory_skill_proposal_diff][:2] == ['field', 'added']
    assert view.memory_notice == ''

    await proposals_section.select_skill_proposal(view, container, user_id=USER, proposal_id=_OTHER_PROPOSAL)
    assert view.memory_skill_proposal_id == ''
    assert view.memory_skill_proposal_detail == {}
    assert view.memory_skill_proposal_diff == []
    assert view.memory_notice == 'Предложение недоступно.'
    assert view.memory_notice_kind == 'error'


@pytest.mark.parametrize(
    ('outcome', 'expected_notice', 'polling'),
    [
        ('queued', 'Анализ диалогов поставлен в очередь.', True),
        ('already_running', 'Анализ диалогов уже выполняется.', True),
        ('paused', 'Куратор скиллов на паузе.', False),
        ('disabled', 'Куратор скиллов выключен настройкой установки.', False),
        ('failed', 'Не удалось запустить анализ диалогов.', False),
    ],
)
async def test_section_request_skill_curation_outcomes(
    outcome: str,
    expected_notice: str,
    polling: bool,
) -> None:
    """Ручной запуск куратора скиллов показывает честный исход и запускает polling."""
    view = _state(memory_enabled=True, memory_skill_curator_enabled=True)
    facade = FakeMemoryFacade()
    facade.request_skill_curation_result = SkillCurationRequestResult(
        outcome=outcome,
        job_id='skill-job-1',
        status='pending' if polling else 'failed',
        error_code='tombstone_unavailable' if outcome == 'failed' else None,
    )
    container = cast('Any', make_container(facade=facade))

    await proposals_section.request_skill_curation(view, container, user_id=USER)

    assert view.memory_notice == expected_notice
    assert view.memory_notice_kind == ('info' if outcome != 'failed' else 'error')
    assert view.memory_skill_curation_polling is polling
    assert [kwargs for name, kwargs in facade.calls if name == 'request_skill_curation'] == [{'user_id': USER}]


async def test_section_request_skill_curation_guards_paused_and_active_job() -> None:
    """На паузе, при выключенном кураторе или активной задаче запрос не уходит."""
    facade = FakeMemoryFacade()
    container = cast('Any', make_container(facade=facade))

    for view in (
        _state(memory_enabled=True, memory_skill_curator_enabled=True, memory_skill_curator_paused=True),
        _state(memory_enabled=True, memory_skill_curator_enabled=False),
        _state(memory_enabled=True, memory_skill_curator_enabled=True, memory_skill_curation_status='running'),
    ):
        await proposals_section.request_skill_curation(view, container, user_id=USER)

    assert all(name != 'request_skill_curation' for name, _ in facade.calls)


async def test_section_poll_skill_curation_terminal_refreshes_proposals_and_overview() -> None:
    """Терминальный статус объявляется, останавливает опрос и перечитывает данные."""
    view = _state(
        memory_enabled=True,
        memory_skill_curator_enabled=True,
        memory_skill_curation_status='running',
        memory_skill_curation_polling=True,
        memory_skill_curation_job_id='job-1',
        memory_skill_proposals_loaded=True,
    )
    facade = FakeMemoryFacade()
    facade.skill_curation_status_result = SkillCurationStatusView(
        job_id='job-1',
        status='completed',
        trigger='manual',
        created_at=NOW,
        updated_at=NOW,
        finished_at=NOW,
    )
    container = cast('Any', make_container(facade=facade))

    await proposals_section.poll_skill_curation(view, container, user_id=USER)

    assert view.memory_skill_curation_status == 'completed'
    assert view.memory_skill_curation_polling is False
    assert view.memory_notice == 'Скиллы обновлены по итогам диалогов.'
    names = [name for name, _ in facade.calls]
    assert 'skill_curator_overview' in names
    assert 'list_skill_proposals' in names


async def test_section_poll_skill_curation_failure_is_safe_and_stops_after_cap() -> None:
    """Ошибка статуса не раскрывает код и после серии отказов останавливает опрос."""
    view = _state(
        memory_enabled=True,
        memory_skill_curator_enabled=True,
        memory_skill_curation_status='running',
        memory_skill_curation_polling=True,
    )
    facade = FakeMemoryFacade()
    facade.skill_curation_status_result = SkillCurationStatusView(
        job_id='job-1',
        status='failed',
        error_code='model_failed',
    )
    container = cast('Any', make_container(facade=facade))

    await proposals_section.poll_skill_curation(view, container, user_id=USER)
    assert view.memory_notice == 'Не удалось запустить анализ диалогов.'
    assert view.memory_skill_curation_polling is False

    failing = _state(
        memory_enabled=True,
        memory_skill_curator_enabled=True,
        memory_skill_curation_status='pending',
        memory_skill_curation_polling=True,
    )
    bad_facade = FakeMemoryFacade()
    bad_facade.failures['skill_curation_status'] = RuntimeError('db down')
    bad_container = cast('Any', make_container(facade=bad_facade))
    for _ in range(proposals_section.SKILL_CURATION_MAX_POLL_ERRORS):
        await proposals_section.poll_skill_curation(failing, bad_container, user_id=USER)

    assert failing.memory_skill_curation_polling is False
    assert failing.memory_skill_curation_poll_errors == proposals_section.SKILL_CURATION_MAX_POLL_ERRORS
    assert 'Статус анализа диалогов недоступен' in failing.memory_notice


async def test_section_proposal_approve_and_rollback_flow() -> None:
    """Approve применяет предложение, обновляет скиллы и открывает Rollback."""
    view = _state(
        memory_enabled=True,
        memory_user_skills_enabled=True,
        memory_skill_curator_enabled=True,
        memory_skill_proposals_loaded=True,
    )
    facade = FakeMemoryFacade()
    row = make_skill_proposal_view('prop-1')
    detail = make_skill_proposal_detail(row)
    facade.skill_proposals = [row]
    facade.skill_proposal_details['prop-1'] = detail
    facade.skill_proposal_diffs['prop-1'] = make_skill_proposal_diff('prop-1')
    container = cast('Any', make_container(facade=facade))

    await proposals_section.approve_skill_proposal(view, container, user_id=USER, proposal_id='prop-1')

    assert view.memory_notice == 'Предложение применено.'
    assert view.memory_notice_kind == 'success'
    assert view.memory_skill_proposal_detail['status'] == 'applied'
    assert view.memory_skill_proposal_detail['status_label'] == 'Применено'
    assert 'list_skills' in [name for name, _ in facade.calls]

    await proposals_section.rollback_skill_proposal(view, container, user_id=USER, proposal_id='prop-1')

    assert view.memory_notice == 'Применение откачено.'
    assert view.memory_skill_proposal_detail['status'] == 'rolled_back'
    assert view.memory_skill_proposal_detail['status_label'] == 'Откачено'


async def test_section_proposal_reject_and_conflict_handling() -> None:
    """Reject обновляет статус; конфликт и чужой id дают безопасные сообщения."""
    view = _state(memory_enabled=True, memory_skill_curator_enabled=True, memory_skill_proposals_loaded=True)
    facade = FakeMemoryFacade()
    row = make_skill_proposal_view('prop-1')
    facade.skill_proposals = [row]
    facade.skill_proposal_details['prop-1'] = make_skill_proposal_detail(row)
    facade.skill_proposal_diffs['prop-1'] = make_skill_proposal_diff('prop-1')
    container = cast('Any', make_container(facade=facade))

    await proposals_section.reject_skill_proposal(view, container, user_id=USER, proposal_id='prop-1')
    assert view.memory_notice == 'Предложение отклонено.'
    assert view.memory_skill_proposal_detail['status'] == 'rejected'

    view.memory_skill_proposal_detail = skill_proposal_detail_view(make_skill_proposal_detail(row), locale='ru')
    facade.failures['reject_skill_proposal'] = VersionConflictError('Уже обработано')
    await proposals_section.reject_skill_proposal(view, container, user_id=USER, proposal_id='prop-1')
    assert view.memory_notice == 'Предложение или скилл изменились. Данные обновлены.'
    assert view.memory_notice_kind == 'error'

    facade.failures['approve_skill_proposal'] = NotFoundError('Нет')
    await proposals_section.approve_skill_proposal(view, container, user_id=USER, proposal_id=_OTHER_PROPOSAL)
    assert view.memory_notice == 'Предложение недоступно.'


async def test_section_edit_proposal_uses_only_human_form_fields() -> None:
    """Правка отправляет `UserSkillFields` из формы без metadata/include_tools/frontmatter."""
    view = _state(
        memory_enabled=True,
        memory_skill_curator_enabled=True,
        memory_skill_proposal_id='prop-1',
    )
    facade = FakeMemoryFacade()
    row = make_skill_proposal_view('prop-1')
    facade.skill_proposals = [row]
    facade.skill_proposal_details['prop-1'] = make_skill_proposal_detail(row)
    facade.skill_proposal_diffs['prop-1'] = make_skill_proposal_diff('prop-1')
    container = cast('Any', make_container(facade=facade))
    await proposals_section.select_skill_proposal(view, container, user_id=USER, proposal_id='prop-1')

    proposals_section.open_proposal_edit(view)
    assert view.memory_skill_proposal_editing is True
    assert view.memory_skill_name == 'План встречи'
    assert 'Собери участников и цель' in view.memory_skill_steps
    view.memory_skill_description = 'Новое описание'
    view.memory_skill_steps = 'Шаг один\nШаг два'

    await proposals_section.save_proposal_edit(view, container, user_id=USER)

    edit_calls = [kwargs for name, kwargs in facade.calls if name == 'edit_skill_proposal']
    assert len(edit_calls) == 1
    sent = edit_calls[0]['fields']
    assert isinstance(sent, UserSkillFields)
    assert sent.description == 'Новое описание'
    assert sent.steps == ('Шаг один', 'Шаг два')
    assert set(sent.__dataclass_fields__) == {
        'name',
        'description',
        'when_to_use',
        'when_not_to_use',
        'steps',
        'boundaries',
        'verification',
    }
    assert view.memory_skill_proposal_editing is False
    assert view.memory_notice == 'Предложение изменено. Проверьте изменения и подтвердите.'
    assert view.memory_skill_proposal_detail['name'] == 'План встречи'


async def test_section_route_query_opens_skills_tab_and_proposal() -> None:
    """Query `proposal=<id>` открывает вкладку скиллов и выбранное предложение."""
    view = _state(memory_enabled=True, memory_user_skills_enabled=True, memory_skill_curator_enabled=True)
    facade = FakeMemoryFacade()
    row = make_skill_proposal_view('prop-1')
    facade.skill_proposals = [row]
    facade.skill_proposal_details['prop-1'] = make_skill_proposal_detail(row)
    facade.skill_proposal_diffs['prop-1'] = make_skill_proposal_diff('prop-1')
    container = cast('Any', make_container(facade=facade))

    await memory_section.apply_route_query(view, container, user_id=USER, tab='', revision='', proposal='prop-1')

    assert view.memory_tab == 'skills'
    assert view.memory_skills_loaded is True
    assert view.memory_skill_proposals_loaded is True
    assert view.memory_skill_proposal_id == 'prop-1'
    assert view.memory_skill_proposal_detail['title'] == 'План встречи'
    assert view.memory_notice == ''


def test_memory_route_and_derivations_for_skill_proposals() -> None:
    """Builder маршрута и нормализаторы фильтра/расписания живут в одном месте."""
    assert memory_route(tab='skills', proposal='p-1') == '/memory?tab=skills&proposal=p-1'
    assert derivations.normalize_skill_proposal_filter(['Pending']) == 'pending'
    assert derivations.normalize_skill_proposal_filter('bogus') == 'all'
    assert derivations.normalize_skill_schedule_type('interval') == 'interval'
    assert derivations.normalize_skill_schedule_type(['bogus']) == 'cron'


def test_state_reset_clears_skill_curator_fields() -> None:
    """Смена principal не оставляет выбранное предложение, diff и форму правки."""
    view = _state(
        memory_skill_curator_enabled=True,
        memory_skill_proposals=[{'proposal_id': 'prop-1'}],
        memory_skill_proposal_id='prop-1',
        memory_skill_proposal_detail={'proposal_id': 'prop-1'},
        memory_skill_proposal_diff=[{'row_id': '0'}],
        memory_skill_proposal_filter='pending',
        memory_skill_curation_polling=True,
        memory_skill_proposal_editing=True,
    )

    view.reset_content()

    assert view.memory_skill_curator_enabled is False
    assert view.memory_skill_proposals == []
    assert view.memory_skill_proposal_id == ''
    assert view.memory_skill_proposal_detail == {}
    assert view.memory_skill_proposal_diff == []
    assert view.memory_skill_proposal_filter == 'all'
    assert view.memory_skill_curation_polling is False
    assert view.memory_skill_proposal_editing is False


def test_state_labels_and_disabled_button_cover_skill_curator_states() -> None:
    """Подписи и disabled-состояния куратора скиллов не прячут выключение за цвет."""
    disabled = _state(memory_enabled=True, memory_skill_curator_enabled=False)
    active = _state(
        memory_enabled=True,
        memory_skill_curator_enabled=True,
        memory_skill_curator_paused=False,
        memory_skill_curation_status='pending',
    )
    paused = _state(
        memory_enabled=True,
        memory_skill_curator_enabled=True,
        memory_skill_curator_paused=True,
        memory_skill_curator_schedule_days=30,
    )

    assert disabled.memory_skill_curator_status_label == 'Куратор скиллов выключен'
    assert disabled.memory_skill_curator_status_tone == 'neutral'
    assert disabled.memory_skill_curate_disabled is True
    assert active.memory_skill_curator_status_label == 'Куратор активен'
    assert active.memory_skill_curator_status_tone == 'success'
    assert active.memory_skill_curate_disabled is True
    assert active.memory_skill_curation_status_label == 'В очереди'
    assert paused.memory_skill_curator_status_label == 'Куратор на паузе'
    assert paused.memory_skill_curator_status_tone == 'warning'
    assert paused.memory_skill_curate_disabled is True
    assert 'раз в 30 дн' in paused.memory_skill_curator_schedule_hint


async def test_memory_events_require_principal_and_call_facade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """События запуска и выбора предложения работают только с подтверждённой сессией."""
    state = _state(memory_enabled=True, memory_skill_curator_enabled=True)
    facade = FakeMemoryFacade()
    row = make_skill_proposal_view('prop-1')
    facade.skill_proposals = [row]
    facade.skill_proposal_details['prop-1'] = make_skill_proposal_detail(row)
    facade.skill_proposal_diffs['prop-1'] = make_skill_proposal_diff('prop-1')
    container = cast('Any', make_container(facade=facade))

    class _Principal:
        locale = 'ru'

        async def ensure_valid(self) -> str:
            return USER

    async def _get_state(_self: Any, _cls: Any) -> Any:
        return _Principal()

    monkeypatch.setattr(MemoryState, 'get_state', _get_state)
    monkeypatch.setattr('src.ui_reflex.workspace.memory_state.get_app_container', lambda: container)

    async for _ in state.request_skill_curation():
        pass
    assert 'request_skill_curation' in [name for name, _ in facade.calls]
    await state.select_memory_skill_proposal('prop-1')
    assert state.memory_skill_proposal_id == 'prop-1'
    assert state.memory_skill_proposal_detail['name'] == 'План встречи'


def test_component_panel_renders_disabled_and_enabled_states() -> None:
    """Панель куратора скиллов рисует disabled-состояние и элементы управления."""
    markup = _markup(_skill_curator_panel())
    assert 'workspace.memory.skill_curator_disabled_title' in markup
    assert '"data-memory-skill-curator-disabled":"true"' in markup
    assert 'workspace.memory.skill_curator_title' in markup
    assert '"data-action":"memory-skill-curate"' in markup
    assert 'workspace.memory.skill_curator_lead' in markup
    assert 'workspace.memory.skill_proposals_title' in markup
    assert '"data-skill-proposal-filter":"true"' in markup
    assert 'workspace.memory.skill_proposals_filter_all' in markup

    form = _markup(_proposal_edit_form())
    assert '"data-memory-skill-proposal-form":"true"' in form
    assert 'workspace.memory.skill_proposal_edit_save' in form
    assert 'slug' not in form.lower()
    assert 'frontmatter' not in form.lower()
    assert 'include_tools' not in form.lower()
    assert 'metadata' not in form.lower()


def test_skills_tab_includes_curator_panel_with_manual_run() -> None:
    """Кнопка ручного анализа и панель предложений живут прямо во вкладке скиллов."""
    markup = _markup(_skills_tab())

    assert '"data-action":"memory-skill-curate"' in markup
    assert 'workspace.memory.skill_proposals_title' in markup
    assert 'workspace.memory.skill_automode_settings_link' not in markup


def test_component_detail_actions_have_confirmation_for_reject_and_rollback() -> None:
    """Карточка предложения содержит Approve/Edit/Reject/Rollback и confirm-диалоги."""
    markup = _markup(_proposal_detail_card())

    for action in (
        'memory-skill-proposal-approve',
        'memory-skill-proposal-edit',
        'memory-skill-proposal-reject',
        'memory-skill-proposal-reject-confirm',
        'memory-skill-proposal-rollback',
        'memory-skill-proposal-rollback-confirm',
    ):
        assert f'data-action":"{action}"' in markup or action in markup
    assert 'workspace.memory.skill_proposal_rationale_label' in markup
    assert 'workspace.memory.skill_proposal_diff_title' in markup
    assert '"data-skill-proposal-diff"' in markup


async def test_section_route_query_foreign_proposal_is_safe_notice() -> None:
    """Чужой/неизвестный proposal в URL открывает вкладку, но не раскрывает существование."""
    view = _state(memory_enabled=True, memory_user_skills_enabled=True, memory_skill_curator_enabled=True)
    facade = FakeMemoryFacade()
    facade.skill_proposals = []
    container = cast('Any', make_container(facade=facade))

    await memory_section.apply_route_query(view, container, user_id=USER, tab='', revision='', proposal='unknown-id')

    assert view.memory_tab == 'skills'
    assert view.memory_skill_proposal_id == ''
    assert view.memory_skill_proposal_detail == {}
    assert view.memory_notice == 'Предложение недоступно.'
    assert view.memory_notice_kind == 'error'


async def test_section_error_log_has_no_proposal_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Сбой действия логирует владельца/действие/тип, но не rationale и поля скилла."""
    view = _state(
        memory_enabled=True,
        memory_skill_curator_enabled=True,
        memory_skill_proposal_id='prop-1',
    )
    facade = FakeMemoryFacade()
    row = make_skill_proposal_view('prop-1')
    facade.skill_proposals = [row]
    facade.skill_proposal_details['prop-1'] = make_skill_proposal_detail(row)
    facade.failures['approve_skill_proposal'] = RuntimeError('storage down')
    container = cast('Any', make_container(facade=facade))

    with caplog.at_level('ERROR', logger=proposals_section._log.name):
        await proposals_section.approve_skill_proposal(view, container, user_id=USER, proposal_id='prop-1')

    assert view.memory_notice == 'Не удалось выполнить действие с предложением.'
    assert view.memory_notice_kind == 'error'
    record = next(item for item in caplog.records if item.name == proposals_section._log.name)
    assert record.__dict__['user_id'] == USER
    assert record.__dict__['action'] == 'approve_skill_proposal'
    assert record.__dict__['error_type'] == 'RuntimeError'
    assert 'Повторяемая процедура' not in caplog.text
    assert 'План встречи' not in caplog.text


async def test_workspace_route_query_opens_skill_proposal(monkeypatch: pytest.MonkeyPatch) -> None:
    """URL уведомления `?tab=skills&proposal=<id>` открывает вкладку и предложение."""
    memory = _state(
        memory_loaded=True,
        memory_enabled=True,
        memory_user_skills_enabled=True,
        memory_skill_curator_enabled=True,
    )
    workspace = WorkspaceState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]
    workspace.router = RouterData.from_router_data(
        {
            'pathname': '/memory',
            'asPath': '/memory?tab=skills&proposal=prop-1',
            'query': {'tab': 'skills', 'proposal': 'prop-1'},
        }
    )
    facade = FakeMemoryFacade()
    row = make_skill_proposal_view('prop-1')
    facade.skill_proposals = [row]
    facade.skill_proposal_details['prop-1'] = make_skill_proposal_detail(row)
    facade.skill_proposal_diffs['prop-1'] = make_skill_proposal_diff('prop-1')
    container = cast('Any', make_container(facade=facade))

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is MemoryState:
            return memory
        raise LookupError('нет соседнего состояния в этом тесте')

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)

    await workspace._apply_memory_route_query(container, user_id=USER)

    assert memory.memory_tab == 'skills'
    assert memory.memory_skill_proposal_id == 'prop-1'
    assert memory.memory_skill_proposal_detail['title'] == 'План встречи'


async def test_open_skills_tab_first_frame_is_loading_not_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Первое переключение на «Скиллы» не рисует ложную ошибку до загрузки предложений."""
    state = _state(
        memory_enabled=True,
        memory_user_skills_enabled=True,
        memory_skill_curator_enabled=True,
        memory_tab='files',
    )
    facade = FakeMemoryFacade()
    facade.skill_proposals = [make_skill_proposal_view('prop-1')]
    container = cast('Any', make_container(facade=facade))

    class _Principal:
        locale = 'ru'

        async def ensure_valid(self) -> str:
            return USER

    async def _get_state(_self: Any, _cls: Any) -> Any:
        return _Principal()

    monkeypatch.setattr(MemoryState, 'get_state', _get_state)
    monkeypatch.setattr('src.ui_reflex.workspace.memory_state.get_app_container', lambda: container)

    generator = state.open_memory_tab('skills')
    assert inspect.isasyncgen(generator)
    frame = await generator.__anext__()
    del frame

    assert state.memory_tab == 'skills'
    assert state.memory_skills_loaded is False
    assert state.memory_skills_loading is True
    assert state.memory_skill_proposals_loaded is False
    assert state.memory_skill_proposals_loading is True
    assert state.memory_notice == ''

    async for _ in generator:
        pass
    assert state.memory_skill_proposals_loading is False
    assert state.memory_skill_proposals_loaded is True
    assert [row['proposal_id'] for row in state.memory_skill_proposals] == ['prop-1']


def test_proposal_filter_and_long_values_have_accessible_overflow_safe_styles() -> None:
    """Фильтр имеет aria-label и min-width, длинные title/kind/auto переносятся."""
    filter_props = _props(_filter_control())
    filter_raw = _raw(_filter_control())
    row_raw = _raw(_proposal_row(skill_proposal_row(make_skill_proposal_view('prop-1', source_count=1), locale='ru')))
    detail_raw = _raw(_proposal_detail_card())

    assert 'aria-label' in filter_props
    assert 'workspace.memory.skill_proposals_filter_aria' in filter_props
    assert 'minWidth' in filter_raw
    assert 'overflowWrap' in row_raw
    assert 'anywhere' in row_raw
    assert 'overflowWrap' in detail_raw
    assert 'anywhere' in detail_raw
    assert 'minWidth' in detail_raw


def test_proposal_detail_has_single_status_badge_and_shows_auto_reason() -> None:
    """При busy остаётся один бейдж статуса; причина auto-решения выводится рядом."""
    raw = _raw(_proposal_detail_card())

    assert raw.count('data-skill-proposal-status') == 1
    assert 'auto_reason_label' in raw
    assert 'warning' in raw
