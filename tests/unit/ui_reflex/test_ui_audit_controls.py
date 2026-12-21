"""Контракт UI-аудита: подписи форм, нейтральные контролы и порядок «Сегодня».

Тесты фиксируют подтверждённые пункты аудита: поля формы целей получают
видимые подписи и связь `label → control`, вторичные действия не красятся
акцентом, переключатель темы и утилитарные кнопки уведомлений нейтральны, а
стартовый экран не показывает псевдо-чипы и ставит продолжение работы перед
сценариями.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from src.ui_reflex.design.appearance import theme_option_button
from src.ui_reflex.design.layout import SIZES, TYPE
from src.ui_reflex.workspace.components.goals import _actions, _form, goals_content
from src.ui_reflex.workspace.components.notifications import _item, _panel, _trigger
from src.ui_reflex.workspace.components.today import _queue_card, _today_content, _today_head

if TYPE_CHECKING:
    import reflex as rx

_ROOT = Path(__file__).resolve().parents[3]
_COMPONENTS = _ROOT / 'src' / 'ui_reflex' / 'workspace' / 'components'
_GOALS = _COMPONENTS / 'goals.py'
_NOTIFICATIONS = _COMPONENTS / 'notifications.py'
_TODAY = _COMPONENTS / 'today.py'
_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')


def _markup(component: rx.Component) -> str:
    """Плоское дерево компонента: подписи, `Var`-выражения и props."""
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


def _queue_item() -> dict[str, str]:
    """Предложение HITL в том виде, в каком его отдаёт проекция «Сегодня»."""
    return {
        'proposal_id': 'p1',
        'kind': 'support_issue',
        'base_version': 'v3',
        'rationale': 'r',
        'after_text': 'b',
        'conversation_id': 'c1',
        'run_id': 'r1',
        'created_at': '',
        'created_at_iso': '2026-11-15T06:30:00+00:00',
        'origin_subagent': '',
        'issue_title': 'Ошибка в настройках',
        'issue_repo': 'example/support',
        'issue_labels': 'bug',
    }


def _unthemed_soft_ghost_buttons(path: Path) -> list[str]:
    """Найти `rx.button` с `soft`/`ghost`, не задавшие нейтральную схему."""
    tree = ast.parse(path.read_text(encoding='utf-8'))
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (
            isinstance(func, ast.Attribute)
            and func.attr == 'button'
            and isinstance(func.value, ast.Name)
            and func.value.id == 'rx'
        ):
            continue
        keywords = {keyword.arg: keyword.value for keyword in node.keywords if keyword.arg}
        variant = keywords.get('variant')
        if not (isinstance(variant, ast.Constant) and variant.value in {'soft', 'ghost'}):
            continue
        scheme = keywords.get('color_scheme')
        if not (isinstance(scheme, ast.Constant) and scheme.value == 'gray'):
            offenders.append(f'{path.name}:{node.lineno}')
    return offenders


def test_goals_form_fields_have_labels_and_linked_ids() -> None:
    """Поля формы целей получили постоянные подписи, а не только aria-label."""
    # Act
    markup = _markup(_form())

    # Assert
    for field_id, label_key in (
        ('goal-title', 'goals.title_label'),
        ('goal-contract', 'goals.contract_label'),
        ('goal-steps', 'goals.steps_label'),
    ):
        assert f'htmlFor:"{field_id}"' in markup
        assert f'id:"{field_id}"' in markup
        assert label_key in markup
    for placeholder_key in ('goals.title_placeholder', 'goals.contract_placeholder', 'goals.steps_placeholder'):
        assert placeholder_key in markup
    assert 'aria-label' not in markup
    assert 'gap:"4"' in markup
    # Создание цели остаётся единственным primary действием формы.
    assert 'variant:"solid"' in markup
    assert 'var(--sis-accent-solid)' in markup


def test_goals_content_has_eyebrow_and_icon_refresh() -> None:
    """Шапка целей называет роль раздела, а обновление стало иконочной кнопкой."""
    # Act
    markup = _markup(goals_content())

    # Assert
    assert markup.index('goals.eyebrow') < markup.index('goals.page_title')
    assert '"data-icon-button":"refresh-goals"' in markup
    assert 'goals.refresh' in markup
    assert 'load_goals' in markup


def test_goals_actions_use_semantic_button_styles() -> None:
    """Решение и отмена не наследуют коралловый акцент, запуск остаётся primary."""
    # Arrange
    item = {
        'goal_id': 'goal-1',
        'can_start': 'true',
        'can_decide': 'true',
        'can_cancel': 'true',
    }

    # Act
    markup = _markup(_actions(item))

    # Assert
    for token in (
        'var(--sis-accent-solid)',
        'var(--sis-on-accent)',
        'var(--sis-accent-solid-hover)',
        'var(--sis-success-solid)',
        'var(--sis-on-success)',
        'var(--sis-success-solid-hover)',
        'var(--sis-danger-bg)',
        'var(--sis-danger-text)',
        'var(--sis-surface-muted-bg)',
        'var(--sis-text-secondary)',
    ):
        assert token in markup, token
    assert 'color:"gray"' in markup
    assert 'variant:"soft"' not in markup


@pytest.mark.parametrize('path', [_GOALS, _NOTIFICATIONS], ids=['goals', 'notifications'])
def test_soft_and_ghost_buttons_have_neutral_color_scheme(path: Path) -> None:
    """Утилитарные soft/ghost-кнопки задают схему явно и не получают акцент."""
    # Act
    offenders = _unthemed_soft_ghost_buttons(path)

    # Assert
    assert offenders == []


def test_theme_option_button_uses_neutral_appearance_tokens() -> None:
    """Переключатель темы подсвечивает активный режим нейтральной парой токенов."""
    # Arrange
    component = theme_option_button('dark', 'nav.theme_dark')

    # Act
    markup = _markup(component)

    # Assert
    for token in (
        'var(--sis-nav-active-bg)',
        'var(--sis-surface-muted-bg)',
        'var(--sis-text-primary)',
        'var(--sis-text-secondary)',
        'var(--sis-border-control)',
        'var(--sis-border-default)',
    ):
        assert token in markup, token
    assert f'["minHeight"] : "{SIZES.touch_min}"' in markup
    assert 'color:"gray"' in markup
    assert 'variant:"soft"' in markup
    assert 'variant:"solid"' not in markup
    assert '"600"' in markup
    assert '"500"' in markup
    assert '"data-theme-option":"dark"' in markup
    assert '"data-active"' in markup
    assert 'aria-pressed' in markup
    assert 'setColorMode("dark")' in markup


def test_notifications_utility_controls_are_neutral() -> None:
    """Колокольчик, запись списка и панель используют нейтральные токены."""
    # Arrange
    item = {
        'notification_id': 'n1',
        'is_read': '0',
        'kind_label': 'Цель готова',
        'created_iso': '2026-11-15T06:30:00+00:00',
    }

    # Act
    trigger = _markup(_trigger())
    entry = _markup(_item(item))
    panel = _markup(_panel())

    # Assert
    assert 'color:"gray"' in trigger
    assert 'variant:"ghost"' in trigger
    assert 'var(--sis-text-secondary)' in trigger
    assert 'var(--sis-surface-muted-bg)' in trigger
    assert 'var(--sis-text-primary)' in trigger
    assert 'color:"gray"' in entry
    assert 'variant:"ghost"' in entry
    assert 'var(--sis-text-primary)' in entry
    assert panel.count('color:"gray"') >= 5
    assert 'variant:"soft"' in panel
    assert 'variant:"ghost"' in panel
    assert 'var(--sis-text-secondary)' in panel


def test_today_head_drops_pseudo_chips_and_uses_display_scale() -> None:
    """Шапка «Сегодня» не дублирует роль раздела бейджами и снижает кегль слогана."""
    # Act
    component = _today_head()
    markup = _markup(component)

    # Assert
    assert 'today.context_personal' not in markup
    assert f'["fontSize"] : "{TYPE.hero}"' not in markup
    assert f'["fontSize"] : "{TYPE.display}"' in markup
    assert 'today.eyebrow' in markup
    assert 'today.hero_title' in markup
    assert 'today.hero_accent' in markup
    assert 'today.lead' in markup
    assert '"data-icon-button":"refresh-today"' in markup
    assert '"data-action":"refresh-today"' in markup
    assert 'today.refresh_aria' in markup
    assert 'today.refresh_hint' in markup


def test_today_content_puts_continue_block_before_tiles() -> None:
    """Порядок «Сегодня»: композер → продолжение работы → сценарии → активность."""
    # Act
    markup = _markup(_today_content())

    # Assert
    composer = markup.index('"data-composer-card":"true"')
    queue = markup.index('"data-today":"queue"')
    active = markup.index('"data-today":"active"')
    finished = markup.index('"data-today":"finished"')
    assert markup.index('today.eyebrow') < composer
    assert composer < queue < active < finished


def test_today_queue_card_uses_semantic_badges() -> None:
    """Плашки очереди HITL — статусные бейджи на токенах, без сырого soft-бейджа."""
    # Act
    markup = _markup(_queue_card(_queue_item()))

    # Assert
    assert 'variant:"soft"' not in markup
    assert 'var(--sis-surface-muted-bg)' in markup
    assert 'chat.approval.support_issue' in markup
    assert 'today.subagent_badge' in markup
    assert 'issue_labels' not in markup or 'chat.approval.issue_labels' in markup


def test_today_module_has_no_raw_badges() -> None:
    """В `today.py` бейджи собирает только `status_badge`, а не сырой `rx.badge`."""
    # Act
    tree = ast.parse(_TODAY.read_text(encoding='utf-8'))
    raw_badges = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == 'badge'
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == 'rx'
    ]

    # Assert
    assert raw_badges == []
