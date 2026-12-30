"""Контракт стартового экрана «Сегодня» и общего композера.

Проверяется то, на что опираются e2e и пользовательский сценарий: слоган и
надзаголовок, композер в первом экране, блок «Продолжить работу» с очередью
и памятью и компактная активность.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.ui_reflex.chat.components import _submit_slot
from src.ui_reflex.chat.composer import composer_card
from src.ui_reflex.i18n import CATALOGS
from src.ui_reflex.workspace.components.today import _today_content

if TYPE_CHECKING:
    import reflex as rx

_ROOT = Path(__file__).resolve().parents[3]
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


def test_today_shows_chat_notice_from_composer_actions() -> None:
    """Отказ отправки из `ChatState` виден на «Сегодня»: панели чата на экране нет."""
    markup = _markup(_today_content())

    assert 'chat_state.notice_rx_state_' in markup
    assert 'chat_state.notice_kind_rx_state_' in markup
    assert 'workspace_state.notice_rx_state_' in markup


def test_today_starts_with_page_head_and_composer() -> None:
    """«Сегодня» — слоган, пояснение и композер, а не равноправные пустые зоны."""
    markup = _markup(_today_content())

    for key in ('today.eyebrow', 'today.hero_title', 'today.hero_accent', 'today.lead', 'today.composer_hint'):
        assert key in markup, key
    assert '"data-composer-card":"true"' in markup
    # Док ставится только у ленты чата: на «Сегодня» второго дока быть не должно.
    assert 'data-composer-dock' not in markup


def test_today_keeps_data_today_markers_and_counters() -> None:
    """Маркеры зон и счётчики сохранены: на них опираются unit-тесты и e2e."""
    markup = _markup(_today_content())

    for marker in ('queue', 'active', 'finished'):
        assert f'"data-today":"{marker}"' in markup, marker
    for counter in ('pending_count', 'active_runs_count', 'finished_runs_count'):
        assert counter in markup, counter
    assert '"data-action":"refresh-today"' in markup


def test_today_continue_block_links_queue_memory_and_review() -> None:
    """«Продолжить работу» ведёт в проверку конкретного предложения и в память."""
    markup = _markup(_today_content())

    assert 'data-continue' in markup
    assert '/review/' in markup
    assert '/memory' in markup
    for key in ('today.continue_heading', 'today.continue_proposal', 'today.continue_memory_title'):
        assert key in markup, key


def test_composer_module_does_not_depend_on_chat_components() -> None:
    """Композер не импортирует ленту: иначе цикл `composer ↔ components`."""
    source = (_ROOT / 'src' / 'ui_reflex' / 'chat' / 'composer.py').read_text(encoding='utf-8')

    assert not re.search(r'^\s*(from|import)\s+src\.ui_reflex\.chat\.components', source, re.MULTILINE)


def test_composer_card_marks_dock_only_when_asked() -> None:
    """`data-composer-dock` — только у дока чата; стартовый экран его не получает."""
    inline = _markup(composer_card(dock=False))
    docked = _markup(composer_card(dock=True))

    assert '"data-composer-card":"true"' in inline
    assert 'data-composer-dock' not in inline
    assert '"data-composer-dock":"true"' in docked
    # Safe-area нужен только доку: стартовый экран не касается краёв устройства.
    assert 'safe-area-inset-bottom' in docked
    assert 'safe-area-inset-bottom' not in inline


def test_composer_footer_holds_context_and_parameters() -> None:
    """Контекст и параметры живут в композере, отправка — единственное действие."""
    markup = _markup(composer_card(dock=False))

    for marker in ('data-composer-context', 'data-composer-settings', 'data-model-select', 'data-reasoning-select'):
        assert marker in markup, marker
    assert '"data-action":"send"' in markup
    assert '"data-action":"queue"' not in markup
    assert 'chat.composer.context' in markup
    assert 'chat.composer.settings' in markup
    # Две взаимоисключающие ветки одной кнопки: отправка и стоп, обе 44 px.
    assert _markup(_submit_slot()).count('["minWidth"] : "44px"') == 2


def test_new_sections_exist_in_both_catalogs() -> None:
    """Новые подписи секциями есть в обеих локалях: EN-рендер не даёт пустоту."""
    keys = (
        'today.eyebrow',
        'today.hero_title',
        'today.hero_accent',
        'today.lead',
        'today.composer_hint',
        'today.continue_heading',
        'today.continue_memory_title',
        'today.research_recent',
        'today.research_all',
        'today.scheduled_run',
        'chat.composer.context',
        'chat.composer.settings',
    )
    for key in keys:
        assert key in CATALOGS['ru'], key
        assert key in CATALOGS['en'], key
