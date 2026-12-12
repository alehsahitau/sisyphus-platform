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
    _memory_card,
    _memory_content,
    _run_row,
)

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


def _memory_item(*, is_candidate: str = '0') -> dict[str, str]:
    """Запись памяти в том виде, в каком её отдаёт `memory_view`."""
    return {
        'memory_id': '11111111-2222-3333-4444-555555555555',
        'logical_id': '11111111-2222-3333-4444-555555555555',
        'revision': '1',
        'kind': 'semantic',
        'kind_label': 'предпочтение',
        'content': 'Целевые роли: AI Engineer',
        'value_text': 'AI Engineer',
        'slot_key': 'target.role',
        'status': 'candidate' if is_candidate == '1' else 'active',
        'status_label': 'на подтверждении' if is_candidate == '1' else 'применяется',
        'confirmation': 'pending',
        'scope': 'global',
        'origin': 'user_ui',
        'is_pinned': '0',
        'is_candidate': is_candidate,
        'is_historical': '0',
        'observed_at': '15.11 06:00',
        'observed_at_iso': '2026-11-15T06:00:00+00:00',
        'valid_from': '15.11 06:00',
        'valid_from_iso': '2026-11-15T06:00:00+00:00',
        'valid_to': '',
        'valid_to_iso': '',
        'source_ref': '',
        'source_refs_text': '',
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


def test_memory_card_keeps_candidate_actions_and_collapses_edit() -> None:
    """Запись памяти: кандидат подтверждают из строки, правка спрятана в раскрытие."""
    # Arrange
    candidate = _memory_card(_memory_item(is_candidate='1'))

    # Act
    markup = _markup(candidate)

    # Assert
    assert 'на подтверждении' in markup
    assert 'common.confirm' in markup
    assert 'common.reject' in markup
    assert 'details' in markup
    assert 'memory-value-11111111-2222-3333-4444-555555555555' in markup
    assert '"data-action":"delete-memory-confirm"' in markup


def test_memory_content_renders_single_empty_state() -> None:
    """Пустота памяти — одно место: карточка пустого состояния, а не notice."""
    # Arrange
    component = _memory_content()

    # Act
    markup = _markup(component)

    # Assert
    assert markup.count('"data-empty-state":"true"') == 1
    assert 'workspace.memory.empty_title' in markup


def test_memory_clear_lives_in_collapsed_danger_block() -> None:
    """Очистка памяти — свёрнутый danger-блок с вводом подтверждения."""
    # Arrange
    component = _memory_content()

    # Act
    markup = _markup(component)

    # Assert
    assert 'details' in markup
    assert 'memory-clear-confirm' in markup
    assert 'workspace.memory.clear_title' in markup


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
        'workspace.memory.new_rule_label',
        'workspace.memory.new_rule_hint',
        'workspace.memory.new_value_label',
        'workspace.memory.clear_label',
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
