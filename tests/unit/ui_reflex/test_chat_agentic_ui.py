"""Регрессии агентной ленты: живой запуск, шаги, HITL-diff, квитанция и роли."""

from __future__ import annotations

import inspect
import re
from typing import Any

import pytest
import reflex as rx

from src.ui_reflex.blocks.chat import message_bubble
from src.ui_reflex.chat.components import (
    _ACTIVITY_OPEN_DEFAULT,
    _activity_row,
    _approval_card,
    _approval_receipt,
    _live_run_row,
    _message_bubble,
    _steps_group,
    _terminal_status_row,
    _timeline_item,
)
from src.ui_reflex.chat.components_activity import _activity_full_button
from src.ui_reflex.chat.state import ChatState

_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')

#: Минимальная карточка внешнего вызова: поля совпадают с `approval_view`.
_APPROVAL_BASE: dict[str, Any] = {
    'proposal_id': 'p1',
    'kind': 'mcp_tool',
    'kind_label': 'внешний инструмент',
    'tool': 'mcp__demo__lookup',
    'section': 'mcp_tool',
    'base_version': 'v1',
    'rationale': 'причина',
    'before_text': '',
    'after_text': '{"query": "x"}',
    'origin_subagent': '',
    'issue_title': '',
    'issue_repo': '',
    'issue_labels': '',
}

#: Минимальная карточка правки текста: показывает inline-diff «было/стало».
_EDIT_BASE: dict[str, Any] = {
    **_APPROVAL_BASE,
    'kind': 'generic_edit',
    'kind_label': 'правка',
    'tool': '',
    'section': 'summary',
    'before_text': 'старое',
    'after_text': 'новое',
}


def _markup(component: Any) -> str:
    """Плоское дерево компонента: props, дети и `Var`-выражения одним текстом."""
    chunks: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == 'props' and isinstance(value, (list, tuple)):
                    chunks.extend(str(item) for item in value)
                else:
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
    return _UNICODE_ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), '\n'.join(chunks))


def _details_open_props(component: rx.Component) -> list[str]:
    """Пропсы `open` нативных `<details>` в обеих ветках условного рендера."""
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get('name') == '"details"':
                props = [str(prop) for prop in node.get('props', [])]
                if any('activity-details-' in prop for prop in props):
                    found.extend(prop for prop in props if prop.startswith('open:'))
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)

    walk(component.render())
    assert len(found) == 2, found
    return found


def _steps_item(active: str) -> dict[str, str]:
    """Элемент ленты «группа шагов» с признаком активности."""
    return {
        'kind': 'steps',
        'run_id': 'run-steps',
        'summary': 'Поиск в памяти',
        'summary_short': 'Поиск в памяти',
        'severity': 'ok',
        'hidden_label': '',
        'active': active,
        'single': '0',
        'summary_kind': 'memory',
        'has_details': '1',
        'sample_label': '',
        'problems_note': '',
    }


def _activity_item_fields(**overrides: Any) -> dict[str, Any]:
    """Строка шага по контракту проекции: безопасное превью без служебных чисел."""
    base = {
        'row_id': 'c1',
        'run_id': 'run-1',
        'tool': 'search_memory',
        'kind': 'memory',
        'label': 'Поиск в памяти',
        'status': 'ok',
        'status_label': 'готово',
        'detail': '',
        'duration': '0,4 с',
        'attempts': '1',
        'attempts_label': 'попыток: 1',
        'scope': 'root',
        'affects': 'memory',
        'args_preview': '{"query":"x"}',
        'result_preview': '{"status":"ok","data":{"items":[]}}',
        'args_truncated': '0',
        'result_truncated': '0',
        'preview_kind': 'memory',
        'preview_title': '',
        'preview_subtitle': '',
        'preview_quote': 'Запуск платёжного сервиса',
        'preview_source': 'Из памяти',
        'preview_items': [],
        'preview_truncated': '0',
        'preview_line': 'Запуск платёжного сервиса',
        'preview_version': '',
        'has_details': '1',
        'show_affects': '0',
        'subagent_kind': 'default',
        'is_subagent': '0',
    }
    return {**base, **overrides}


def test_live_run_row_renders_spinner_summary_and_status() -> None:
    """Живая строка запуска — строка без карточки с ролью status и спиннером."""
    item = {
        'kind': 'live',
        'run_id': 'run-live',
        'summary': 'Обрабатываю запрос…',
        'summary_short': 'Обрабатываю…',
        'severity': 'running',
    }

    for component in (_live_run_row(item), _timeline_item(item)):
        markup = _markup(component)
        assert '"data-live-run":"true"' in markup
        assert '"data-run-id":"run-live"' in markup
        assert 'Обрабатываю запрос…' in markup
        assert 'Обрабатываю…' in markup
        assert 'activity-motion' in markup
        assert 'LucideCircleDot' in markup
        assert 'role:"status"' in markup
        assert '"aria-live":"polite"' in markup
        assert '"aria-atomic":"true"' in markup
        assert '["minHeight"] : "44px"' in markup
        assert '["minHeight"] : "40px"' in markup
        assert 'var(--sis-surface-card)' not in markup
        assert '"border"' not in markup
        assert '"background"' not in markup


def test_live_run_row_falls_back_to_processing_without_summary() -> None:
    """Live без текста не оставляет пустую карточку: подпись берётся из каталога."""
    item = {'kind': 'live', 'run_id': 'run-live', 'summary': '', 'summary_short': '', 'severity': 'running'}

    markup = _markup(_timeline_item(item))

    assert markup.count('"data-live-run":"true"') == 1
    assert 'chat.activity.processing' in markup
    assert 'chat.activity.processing_short' in markup


def test_timeline_item_renders_live_from_reactive_var() -> None:
    """Ветка live работает и внутри `rx.foreach`, где элемент — `Var`."""
    item = rx.Var.create(
        {
            'kind': 'live',
            'run_id': 'run-live',
            'summary': 'Обрабатываю запрос…',
            'summary_short': 'Обрабатываю…',
            'severity': 'running',
        }
    )

    markup = _markup(_timeline_item(item))

    assert '"data-live-run":"true"' in markup
    assert 'Обрабатываю запрос…' in markup
    assert 'role:"status"' in markup
    assert 'activity-motion' in markup


@pytest.mark.parametrize('as_var', [False, True])
def test_active_steps_group_is_open_and_finished_uses_default(as_var: bool) -> None:
    """Любая группа стартует свёрнутой: активная не раскрывается сама."""
    active_item: Any = rx.Var.create(_steps_item('1')) if as_var else _steps_item('1')
    finished_item: Any = rx.Var.create(_steps_item('0')) if as_var else _steps_item('0')

    assert _ACTIVITY_OPEN_DEFAULT is False
    expected = ['open:false', 'open:false']
    assert _details_open_props(_steps_group(active_item)) == expected
    assert _details_open_props(_steps_group(finished_item)) == expected

    details_markup = _markup(_steps_group(active_item))
    if as_var:
        assert '?.["active"]' in details_markup
        assert '=== "1"' in details_markup
    else:
        assert 'activity-details-run-steps' in details_markup


def test_approval_card_renders_word_diff_spans_with_tokens() -> None:
    """Правка текста показывает пословный diff с токенами удаления и добавления."""
    item = {
        **_EDIT_BASE,
        'diff_before': [
            {'kind': 'delete', 'text': 'старое'},
            {'kind': 'equal', 'text': ' общее'},
        ],
        'diff_after': [
            {'kind': 'insert', 'text': 'новое'},
            {'kind': 'equal', 'text': ' общее'},
        ],
    }

    markup = _markup(_approval_card(item, state=ChatState))

    assert '"data-approval-diff":"before"' in markup
    assert '"data-approval-diff":"after"' in markup
    assert 'var(--sis-diff-removed-bg)' in markup
    assert 'var(--sis-diff-added-bg)' in markup
    assert 'var(--sis-diff-removed-text)' in markup
    assert 'var(--sis-diff-added-text)' in markup
    assert 'line-through' in markup
    assert 'старое' in markup
    assert 'новое' in markup


def test_approval_card_without_diff_fields_falls_back_to_text() -> None:
    """Старые карточки без `diff_*` и с пустыми списками рисуют исходный текст."""
    for item in (_EDIT_BASE, {**_EDIT_BASE, 'diff_before': [], 'diff_after': []}):
        markup = _markup(_approval_card(item, state=ChatState))
        assert '"data-approval-diff":"before"' in markup
        assert '"data-approval-diff":"after"' in markup
        assert 'старое' in markup
        assert 'новое' in markup


def test_approval_card_renders_diff_from_reactive_var() -> None:
    """Diff из `Var` (лента/состояние) собирается через foreach без ошибок типа."""
    item = {
        **_EDIT_BASE,
        'diff_before': [{'kind': 'delete', 'text': 'старое'}],
        'diff_after': [{'kind': 'insert', 'text': 'новое'}],
    }

    markup = _markup(_approval_card(rx.Var.create(item), state=ChatState))
    state_markup = _markup(_approval_card(ChatState.approvals[0], state=ChatState))

    assert '"data-approval-diff":"before"' in markup
    assert 'var(--sis-diff-removed-text)' in markup
    assert 'var(--sis-diff-added-text)' in markup
    assert '"data-approval-diff":"before"' in state_markup
    assert '?.["diff_before"]' in state_markup
    assert 'var(--sis-diff-removed-text)' in state_markup


def test_approval_card_actions_have_touch_targets_and_wrap() -> None:
    """Кнопки решения — 44 px с отступами, ссылка проверки в той же строке."""
    markup = _markup(_approval_card({**_EDIT_BASE, 'diff_before': [], 'diff_after': []}, state=ChatState))

    assert markup.count('["minHeight"] : "44px"') >= 2
    assert '["paddingInlineStart"] : "16px"' in markup
    assert 'wrap:"wrap"' in markup
    assert '/review/p1' in markup
    assert '"data-action":"open-review"' in markup
    assert 'chat.approval.approve' in markup
    assert 'chat.approval.reject' in markup


def test_approval_receipt_is_compact_chip_with_history_link() -> None:
    """Квитанция решения — чип с иконкой тона, подписью и ссылкой на историю."""
    row = _approval_receipt({'label': 'Решение: подтверждено (1)', 'tone': 'approved', 'receipt_id': 'r1:p1'})

    assert (row.custom_attrs or {}).get('data-approval-receipt') == 'r1:p1'
    assert len(getattr(row, 'children', []) or []) >= 4
    markup = _markup(row)
    assert 'Решение: подтверждено (1)' in markup
    assert '"data-approval-receipt":"r1:p1"' in markup
    assert 'var(--sis-surface-muted-bg)' in markup
    assert '["minHeight"] : "32px"' in markup
    assert 'nav.history' in markup
    assert '/history' in markup
    assert 'LucideHistory' in markup
    assert '"data-action":"open-receipt-history"' in markup
    assert 'var(--sis-success-text)' in markup
    # Отказ — спокойная квитанция решения, а не красный сигнал сбоя.
    assert 'var(--sis-danger-text)' not in markup
    assert 'var(--sis-text-secondary)' in markup
    for icon in ('LucideCircleCheck', 'LucideCircleX', 'LucideCircleHelp'):
        assert icon in markup


def test_message_bubble_hides_user_role_and_keeps_assistant_label() -> None:
    """У вопроса нет подписи «Вы», у ответа остаются иконка горы и «Ассистент»."""
    user = _message_bubble({'role': 'user', 'text': 'вопрос'})
    assistant = _message_bubble({'role': 'assistant', 'text': 'ответ'})

    user_markup = _markup(user)
    assistant_markup = _markup(assistant)
    assert '"data-message":"user"' in user_markup
    assert 'chat.role.user' not in user_markup
    assert 'chat.role.assistant' not in user_markup
    assert 'LucideMountain' not in user_markup
    assert 'var(--sis-message-user-bg)' in user_markup
    assert '"data-message":"assistant"' in assistant_markup
    assert 'chat.role.assistant' in assistant_markup
    assert 'LucideMountain' in assistant_markup
    assert 'chat.role.user' not in assistant_markup

    shared_user = _markup(message_bubble({'role': 'user', 'text': 'вопрос'}))
    shared_assistant = _markup(message_bubble({'role': 'assistant', 'text': 'ответ'}))
    assert '"data-message":"user"' in shared_user
    assert 'chat.role.user' not in shared_user
    assert 'chat.role.assistant' not in shared_user
    assert '"data-message":"assistant"' in shared_assistant
    assert 'chat.role.assistant' in shared_assistant


def test_terminal_status_actions_use_touch_targets() -> None:
    """Повтор и переход к настройкам модели — с пресс-таргетом 44 px."""
    item = {
        **_APPROVAL_BASE,
        'kind': 'status',
        'status': 'failed',
        'label': 'Ошибка',
        'detail': 'причина',
        'run_id': 'run-1',
        'index': '0',
    }

    markup = _markup(_terminal_status_row(item))

    assert '"data-terminal-status":"failed"' in markup
    assert '"data-action":"retry-turn"' in markup
    assert '"data-action":"open-model-settings"' in markup
    assert '/profile/settings' in markup
    assert markup.count('["minHeight"] : "44px"') >= 2


@pytest.mark.parametrize('as_var', [False, True])
def test_steps_summary_accessible_name_includes_summary(as_var: bool) -> None:
    """`aria-label` сводки не перекрывает её текст, а заключает его."""
    item: Any = rx.Var.create(_steps_item('0')) if as_var else _steps_item('0')

    markup = _markup(_steps_group(item))
    aria_lines = [line for line in markup.split('\n') if '"aria-label":' in line]

    assert aria_lines
    assert any('chat.activity.aria' in line and 'Поиск в памяти' in line for line in aria_lines)


def test_activity_row_has_single_kind_icon_and_no_service_fields() -> None:
    """На успехе одна иконка типа; числа, статус-подпись и сырой вывод скрыты."""
    label = 'Поиск в памяти'
    item = _activity_item_fields(label=label)
    item.update(
        {
            'args_preview': '{"query":"секретный запрос"}',
            'result_preview': '{"status":"ok","data":{"snapshot_id":"s1"}}',
            'preview_kind': 'none',
            'preview_quote': '',
            'preview_line': '',
            'has_details': '0',
            'show_affects': '0',
        }
    )

    markup = _markup(_activity_row(item))

    assert f'title:"{label}"' in markup
    assert 'LucideBrain' in markup
    assert 'LucideCheck' not in markup
    assert 'LucideCircleCheck' not in markup
    assert '"aria-hidden":"true"' in markup
    assert 'готово' not in markup
    assert '0,4 с' not in markup
    assert 'попыток: 1' not in markup
    assert 'секретный запрос' not in markup
    assert 'snapshot_id' not in markup
    assert '<pre' not in markup
    assert 'FONT_MONO' not in markup
    assert 'monospace' not in markup
    # Успешный шаг без деталей не получает ни раскрытия, ни шеврона.
    assert '"data-step-row"' not in markup
    assert 'LucideChevronDown' not in markup


def test_activity_row_problem_shows_state_icon_and_full_detail() -> None:
    """Проблема читается без раскрытия: знак состояния и причина целиком."""
    reason = 'search_public_web failed: источник недоступен целиком и без обрезания'
    item = _activity_item_fields(
        status='error',
        status_label='ошибка',
        detail=reason,
        preview_kind='none',
        preview_quote='',
        preview_line='',
        has_details='0',
    )

    markup = _markup(_activity_row(item))

    assert 'LucideCircleAlert' in markup
    assert 'LucideBrain' not in markup
    assert reason in markup
    assert 'truncate' not in markup
    assert 'ошибка' not in markup
    assert '0,4 с' not in markup


def test_steps_group_renders_full_trace_button_and_states() -> None:
    """Скрытые шаги раскрываются кнопкой с ленивой загрузкой и честными состояниями."""
    item = {**_steps_item('0'), 'hidden_label': 'Показать все шаги (10)', 'severity': 'ok'}

    markup = _markup(_steps_group(item, state=ChatState))

    assert '"data-action":"show-full-activity"' in markup
    assert '"data-action":"collapse-activity-full"' in markup
    assert 'Показать все шаги (10)' in markup
    assert 'chat.activity.retry_load' in markup
    assert 'chat.activity.full_hide' in markup
    assert 'chat.activity.full_loading' in markup
    assert 'activity_full_notice' in markup
    assert 'activity_full_loaded' in markup
    assert 'activity_full_rows' in markup
    # Ghost-кнопка внутри скроллера без margin='0' создаёт горизонтальный скролл.
    assert "margin='0'" in inspect.getsource(_activity_full_button)
    # Кнопка не заменяет нативный details и существующие селекторы шагов.
    assert 'activity-details-run-steps' in markup
    assert '"data-activity":"true"' in markup
    assert 'var(--sis-surface-card)' not in markup
