"""Контракт раскладки разделов «Память», «Подключения» и «История».

Проверяется то, что видит пользователь и на что опираются e2e: пустое состояние
без пунктира с одним следующим шагом, постоянная подпись над полем, плотные
строки списков и технические идентификаторы только в подсказке.
"""

from __future__ import annotations

import re
from typing import Any

import reflex as rx

from src.ui_reflex.i18n import CATALOGS
from src.ui_reflex.workspace.components import (
    _decision_row,
    _empty_row,
    _empty_state,
    _form_field,
    _history_content,
    _mcp_content,
    _mcp_server_card,
    _memory_content,
    _run_row,
)
from src.ui_reflex.workspace.components.history import _decision_section_label
from src.ui_reflex.workspace.components.memory import _inbox_row
from src.ui_reflex.workspace.components.memory_history import _diff_line
from src.ui_reflex.workspace.components.memory_skills import _skill_form

_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')


def _markup(component: rx.Component) -> str:
    """Плоское дерево компонента: подписи, `Var`-выражения и props.

    Строковые литералы Reflex сериализует с `\\uXXXX`, поэтому эскейпы
    раскрываются: тест сравнивает пользовательский текст, а не его запись.
    """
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
    return _UNICODE_ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), '\n'.join(chunks))


def _run_item() -> dict[str, str]:
    """Строка запуска в том виде, в каком её отдаёт `run_view`."""
    return {
        'run_id': 'e08f5c96a2f04dc39623e615e2bfab96',
        'run_id_short': 'e08f5c96…',
        'conversation_id': 'conv-1',
        'conversation_title': 'Разбор задачи',
        'agent_id': 'assistant',
        'status': 'completed',
        'status_label': 'завершён',
        'status_tone': 'success',
        'created_at': '15.11 06:10',
        'created_at_iso': '2026-11-15T06:10:00+00:00',
        'finished_at': '15.11 06:30',
        'finished_at_iso': '2026-11-15T06:30:00+00:00',
        'is_active': '0',
        'needs_resume': '0',
        'is_hitl': '0',
        'detail': '',
    }


def _server_item() -> dict[str, str]:
    """Строка MCP-сервера в том виде, в каком её отдаёт `mcp_server_view`."""
    return {
        'server_id': 'srv-1',
        'name': 'notion',
        'url': 'https://example.com/mcp',
        'status': 'active',
        'status_label': 'активен',
        'revision': '2',
        'allow_data_egress': '0',
        'last_error': '',
        'token_configured': '1',
        'token_hint': 'mcp-...1234',
    }


def _decision_item() -> dict[str, str]:
    """Строка решения в том виде, в каком её отдаёт `decision_history_view`."""
    return {
        'proposal_id': 'p-1',
        'kind': 'mcp_tool',
        'kind_label': 'вызов внешнего инструмента',
        'section': 'mcp__demo__lookup',
        'status': 'approved',
        'status_label': 'подтверждено',
        'rationale': 'уточнили роль',
        'run_id': 'run-1',
        'conversation_id': 'conv-1',
        'created_at': '15.11 06:00',
        'created_at_iso': '2026-11-15T06:00:00+00:00',
        'decided_at': '15.11 06:05',
        'decided_at_iso': '2026-11-15T06:05:00+00:00',
        'is_pending': '0',
    }


def test_empty_state_is_solid_card_with_single_next_action() -> None:
    """Пустое состояние — сплошная карточка: иконка, объяснение и один шаг."""
    # Arrange
    component = _empty_state(
        'Память пуста',
        'Сохраняются только подтверждённые правила.',
        icon='brain',
        action=rx.link('Предложить правило', href='#memory-rule'),
    )

    # Act
    markup = _markup(component)

    # Assert
    assert 'Память пуста' in markup
    assert 'Сохраняются только подтверждённые правила.' in markup
    assert 'Предложить правило' in markup
    assert 'dashed' not in markup
    assert '"data-empty-state":"true"' in markup


def test_empty_row_has_no_frame_and_stays_one_line() -> None:
    """Пустая группа одной строкой: иконка и короткое объяснение без карточки."""
    # Arrange
    component = _empty_row('activity', 'Запусков пока нет', 'Здесь появится журнал.')

    # Act
    markup = _markup(component)

    # Assert
    assert 'Запусков пока нет' in markup
    assert 'Здесь появится журнал.' in markup
    assert 'dashed' not in markup
    assert '"data-empty-state":"true"' not in markup


def test_form_field_binds_label_to_control() -> None:
    """Подпись стоит над полем и связана с ним через `html_for`, а не через placeholder."""
    # Arrange
    component = _form_field(
        'Название',
        rx.input(name='name', id='mcp-name', placeholder='Например, Notion'),
        hint='Латиница, цифры, `_` и `-`.',
        for_id='mcp-name',
    )

    # Act
    markup = _markup(component)

    # Assert
    assert 'Название' in markup
    assert 'htmlFor:"mcp-name"' in markup
    assert 'Латиница, цифры' in markup


def test_run_row_keeps_technical_ids_secondary() -> None:
    """Строка запуска: тема и статус видны, полный id — только в подсказке."""
    # Arrange
    component = _run_row(_run_item())

    # Act
    markup = _markup(component)

    # Assert
    assert 'Разбор задачи' in markup
    assert 'e08f5c96…' in markup
    assert 'title:"e08f5c96a2f04dc39623e615e2bfab96"' in markup
    assert 'завершён' in markup
    # Дата идёт клиентским моментом с полным title, а не серверной короткой строкой.
    assert 'date:"2026-11-15T06:10:00+00:00"' in markup
    assert 'titleFormat:"D MMMM YYYY, HH:mm [UTC]"' in markup
    assert '"data-icon-button":"run-activity"' in markup
    assert '"data-action":"open-run-chat"' in markup


def test_memory_content_has_one_h1_and_honest_disabled_state() -> None:
    """Память: один `h1`, вкладки и честное выключенное состояние без v1-карточек."""
    # Arrange
    component = _memory_content()

    # Act
    markup = _markup(component)

    # Assert
    assert markup.count('as:"h1"') == 1
    assert 'workspace.memory.title' in markup
    assert 'workspace.memory.disabled_title' in markup
    assert 'workspace.memory.tab_files' in markup
    assert 'workspace.memory.tab_history' in markup
    assert 'workspace.memory.tab_inbox' in markup
    assert 'workspace.memory.tab_skills' in markup
    assert '"data-memory-disabled":"true"' in markup
    assert 'workspace.memory.filter_all' not in markup
    assert 'memory_filter' not in markup


def test_memory_controls_use_switches_and_curate_action() -> None:
    """Управление памятью: тумблеры паузы, текстовые статусы и кнопка куратора."""
    # Arrange
    component = _memory_content()

    # Act
    markup = _markup(component)

    # Assert
    assert 'RadixThemesSwitch' in markup
    assert '"data-memory-switch":"read"' in markup
    assert '"data-memory-switch":"update"' in markup
    assert 'workspace.memory.read_switch' in markup
    assert 'workspace.memory.update_switch' in markup
    assert 'MemoryState.memory_read_status_label' in markup or 'memory_read_status_label' in markup
    assert '"data-action":"memory-curate"' in markup
    assert 'workspace.memory.curate' in markup


def test_memory_clear_lives_in_danger_block_with_dialog() -> None:
    """Очистка памяти — danger-блок с диалогом подтверждения, а не вводом слова."""
    # Arrange
    component = _memory_content()

    # Act
    markup = _markup(component)

    # Assert
    assert 'details' not in markup
    assert 'workspace.memory.clear_title' in markup
    assert 'workspace.memory.clear_description' in markup
    assert '"data-action":"memory-forget"' in markup
    assert '"data-action":"memory-forget-confirm"' in markup
    assert 'workspace.memory.clear_placeholder' not in markup


def test_mcp_add_form_has_labels_helper_and_single_primary() -> None:
    """Форма сервера: подписи у всех полей, подсказки и один primary."""
    # Arrange
    component = _mcp_content()

    # Act
    markup = _markup(component)

    # Assert
    for field_id in ('mcp-name', 'mcp-url', 'mcp-token'):
        assert f'htmlFor:"{field_id}"' in markup
    assert 'workspace.mcp.add' in markup
    assert markup.count('variant:"solid"') == 1


def test_mcp_server_row_uses_switch_and_icon_actions() -> None:
    """Сервер: включение switch, обновление и удаление — иконки с подтверждением."""
    # Arrange
    component = _mcp_server_card(_server_item())

    # Act
    markup = _markup(component)

    # Assert
    assert 'set_mcp_server_enabled' in markup
    assert '"data-icon-button":"refresh-mcp-catalog"' in markup
    assert '"data-icon-button":"delete-mcp-server"' in markup
    assert '"data-action":"delete-mcp-server-confirm"' in markup
    assert 'workspace.mcp.token_manage' in markup
    assert 'RadixThemesSwitch' in markup


def test_history_groups_expose_anchors() -> None:
    """Группы истории адресуемы якорями: разговоры, запуски и решения."""
    # Arrange
    component = _history_content()

    # Act
    markup = _markup(component)

    # Assert
    for anchor in ('history-conversations', 'history-runs', 'history-decisions'):
        assert f'id:"{anchor}"' in markup
        assert f'to:"#{anchor}"' in markup


def test_history_has_one_page_title_and_group_headings() -> None:
    """История: один `h1` страницы и `h2` у трёх групп, а не четыре первых уровня."""
    # Arrange
    component = _history_content()

    # Act
    markup = _markup(component)

    # Assert
    assert markup.count('as:"h1"') == 1
    assert markup.count('as:"h2"') == 3


def test_history_renders_single_empty_state() -> None:
    """Пустая история — одна карточка на весь раздел, а не три пустые группы."""
    # Arrange
    component = _history_content()

    # Act
    markup = _markup(component)

    # Assert
    assert markup.count('"data-empty-state":"true"') == 1


def test_decision_row_is_a_compact_row() -> None:
    """Решение — строка, а не карточка: статус справа, переход иконкой."""
    # Arrange
    component = _decision_row(_decision_item())

    # Act
    markup = _markup(component)

    # Assert
    assert 'mcp__demo__lookup' in markup
    assert 'подтверждено' in markup
    # Обе даты решения — моменты: короткая серверная строка в вёрстку не попадает.
    assert '2026-11-15T06:00:00+00:00' in markup
    assert '2026-11-15T06:05:00+00:00' in markup
    assert '15.11 06:05' not in markup
    assert '"aria-label":' in markup


def test_section_keys_exist_in_both_locales() -> None:
    """Новые подписи есть в обеих локалях: иначе EN-рендер даст пустоту."""
    # Arrange
    keys = (
        'common.empty_state',
        'workspace.memory.title',
        'workspace.memory.disabled_title',
        'workspace.memory.file_path_label',
        'workspace.memory.skill_field_name',
        'workspace.memory.clear_confirm',
        'workspace.memory.tab_history',
        'workspace.mcp.name_label',
        'workspace.mcp.url_label',
        'workspace.mcp.token_label',
        'workspace.mcp.token_hint',
        'workspace.mcp.enabled_label',
        'workspace.mcp.empty_title',
        'workspace.mcp.tools_empty_title',
        'workspace.history.empty_title',
    )

    # Act
    missing = [key for key in keys if key not in CATALOGS['ru'] or key not in CATALOGS['en']]

    # Assert
    assert missing == []


def test_memory_skill_form_uses_only_human_fields() -> None:
    """Форма скилла: человеческие подписи и поля без slug/frontmatter/technical-ключей."""
    # Arrange
    component = _skill_form()

    # Act
    markup = _markup(component)

    # Assert
    for field_id in (
        'memory-skill-name',
        'memory-skill-description',
        'memory-skill-when-to-use',
        'memory-skill-when-not-to-use',
        'memory-skill-steps',
        'memory-skill-boundaries',
        'memory-skill-verification',
    ):
        assert f'htmlFor:"{field_id}"' in markup
        assert f'id:"{field_id}"' in markup
    for key in (
        'workspace.memory.skill_field_name',
        'workspace.memory.skill_field_description',
        'workspace.memory.skill_field_when_to_use',
        'workspace.memory.skill_field_when_not_to_use',
        'workspace.memory.skill_field_steps',
        'workspace.memory.skill_field_boundaries',
        'workspace.memory.skill_field_verification',
    ):
        assert key in markup
    assert 'slug' not in markup.lower()
    assert 'frontmatter' not in markup.lower()
    assert 'permissions' not in markup.lower()


def test_memory_inbox_row_explains_missing_content_and_keeps_delete() -> None:
    """Отсутствующий текст предложения показан честно, удаление остаётся доступным."""
    # Arrange
    item = {
        'inbox_id': 'inbox-1',
        'text': '',
        'content_missing': '1',
        'created_at': '20.11 10:00',
        'created_at_iso': '2026-11-20T10:00:00+00:00',
    }

    # Act
    markup = _markup(_inbox_row(item))

    # Assert
    assert 'workspace.memory.inbox_content_missing' in markup
    assert 'workspace.memory.inbox_discard' in markup
    assert 'discard_memory_inbox_item' in markup


def test_memory_diff_line_preserves_signs_and_wraps_long_lines() -> None:
    """Строка diff помечает вид знаком и переносит длинный текст без обрезки."""
    # Arrange
    item = {'row_id': '1', 'kind': 'added', 'text': '+длинная строка'}

    # Act
    markup = _markup(_diff_line(item))

    # Assert
    assert '"data-diff-kind":"added"' in markup
    assert '+длинная строка' in markup
    assert '["whiteSpace"] : "pre-wrap"' in markup
    assert '["overflowWrap"] : "anywhere"' in markup


def _switch_branch(js_expr: str, case_key: str | None) -> str:
    """Извлечь тело конкретной ветки `case` или `default` из `rx.match`-выражения."""
    marker = 'default:' if case_key is None else f'case JSON.stringify("{case_key}"):'
    assert marker in js_expr, (marker, js_expr)
    tail = js_expr.split(marker, maxsplit=1)[1]
    return tail.split('break;', maxsplit=1)[0]


def test_decision_row_maps_technical_decision_section_keys() -> None:
    """В «Истории» каждая ветка `rx.match` ведёт к своему ключу каталога, не путая подписи."""
    for section, key in (
        ('mcp_tool', 'workspace.decision.kind.mcp_tool'),
        ('support_issue', 'workspace.decision.kind.support_issue'),
    ):
        item = {**_decision_item(), 'section': section}
        expr = str(_decision_section_label(item)._js_expr)
        branch = _switch_branch(expr, section)
        assert f'["{key}"]' in branch, (section, key, branch)
        assert key in _markup(_decision_row(item)), section

    unknown_expr = str(_decision_section_label({**_decision_item(), 'section': 'custom_section'})._js_expr)
    default_branch = _switch_branch(unknown_expr, None)
    assert '"custom_section"' in default_branch

    empty_expr = str(_decision_section_label({**_decision_item(), 'section': ''})._js_expr)
    assert empty_expr.startswith('(true ? ')
    assert 'workspace.placeholder.unknown_title' not in empty_expr
