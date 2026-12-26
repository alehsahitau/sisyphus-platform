"""Контракт UI-аудита: локализованные подписи, семантические бейджи и якоря.

Проверяется то, что видит пользователь: подпись агента запуска показана
локализованной строкой (сырой id остаётся в проекции), бейджи используют
контрастную пару `status_badge` без Radix `soft`/`outline`, а локальные
навигации помечены `data-anchor-nav` для клиентского scrollspy.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from src.application.events import RunStatus
from src.application.runs.dto import RunRecord
from src.ui_reflex.chat.share_components import shared_page
from src.ui_reflex.i18n import CATALOGS
from src.ui_reflex.projection import run_view
from src.ui_reflex.workspace.components.history import _history_content, _run_row
from src.ui_reflex.workspace.components.review import _review_card
from src.ui_reflex.workspace.components.settings import (
    _llm_provider_card,
    _settings_content,
)

if TYPE_CHECKING:
    import reflex as rx

_USER = 'usr_audit'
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


def _iter_rendered(node: Any) -> list[dict[str, Any]]:
    """Все словарные узлы сериализованного дерева (компоненты и их props)."""
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        found.append(node)
        for value in node.values():
            found.extend(_iter_rendered(value))
    elif isinstance(node, (list, tuple)):
        for value in node:
            found.extend(_iter_rendered(value))
    return found


def _raw_soft_badges(component: rx.Component) -> list[list[Any]]:
    """Props бейджей с сырым Radix-вариантом `soft`/`outline`."""
    raw: list[list[Any]] = []
    for node in _iter_rendered(component.render()):
        name = str(node.get('name', ''))
        if not name.endswith('Badge'):
            continue
        props = [str(prop) for prop in node.get('props', [])]
        if any('variant:"soft"' in prop or 'variant:"outline"' in prop for prop in props):
            raw.append(props)
    return raw


def _provider_item() -> dict[str, str]:
    return {
        'provider_id': 'p1',
        'label': 'Zen',
        'base_url': 'https://example.invalid/v1',
        'compatibility': 'openai_chat',
        'default_model': 'm1',
        'models': 'm1, m2',
        'enabled': '1',
        'requires_api_key': '1',
        'key_present': '1',
        'key_hint': 'sk-...3456',
    }


def _review_item() -> dict[str, str]:
    return {
        'proposal_id': 'p1',
        'kind': 'support_issue',
        'kind_label': 'обращение в поддержку',
        'tool': '',
        'rationale': 'описать проблему',
        'after_text': 'Не открывается раздел настроек.',
        'base_version': 'v7',
        'origin_subagent': '',
        'issue_title': 'Настройки не открываются',
        'issue_repo': 'example/support',
        'issue_labels': 'bug',
        'run_id': 'run-1',
        'conversation_id': 'conv-1',
        'created_at': '15.11 06:00',
        'created_at_iso': '2026-11-15T06:00:00+00:00',
    }


def _run(agent_id: str, *, conversation_title: str = '') -> dict[str, str]:
    record = RunRecord(
        run_id='e08f5c96a2f04dc39623e615e2bfab96',
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id=agent_id,
        status=RunStatus.COMPLETED,
        created_at=datetime(2026, 11, 15, 6, 29, tzinfo=UTC),
    )
    return run_view(record, conversation_title=conversation_title)


@pytest.mark.parametrize(
    ('agent_id', 'label_key'),
    [
        ('assistant', 'agent_labels.assistant'),
        ('support_assistant', 'agent_labels.support_assistant'),
        ('research_assistant', 'agent_labels.research_assistant'),
        ('support', 'agent_labels.support'),
        ('unknown_agent', 'agent_labels.default'),
    ],
)
@pytest.mark.parametrize('locale', ['ru', 'en'])
def test_run_view_agent_label_is_localized_and_raw_id_kept(agent_id: str, label_key: str, locale: str) -> None:
    """Подпись агента локализована, неизвестный id даёт нейтральную подпись."""
    # Arrange
    record = RunRecord(
        run_id='run-1',
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id=agent_id,
        status=RunStatus.COMPLETED,
        created_at=datetime(2026, 11, 15, 6, 29, tzinfo=UTC),
    )

    # Act
    row = run_view(record, locale=locale)

    # Assert
    assert row['agent_id'] == agent_id
    assert row['agent_label'] == CATALOGS[locale][label_key]
    assert row['agent_label'] != agent_id


def test_run_row_shows_agent_label_and_keeps_ids_as_hints() -> None:
    """Строка запуска показывает имя агента, а технический id — только в подсказке."""
    # Arrange
    row = _run('support_assistant', conversation_title='Разбор обращения')

    # Act
    markup = _markup(_run_row(row))

    # Assert
    assert 'Разбор обращения' in markup
    assert CATALOGS['ru']['agent_labels.support_assistant'] in markup
    assert 'title:"support_assistant"' in markup
    assert markup.count('title:"support_assistant"') == 1
    assert 'e08f5c96…' in markup
    assert 'title:"e08f5c96a2f04dc39623e615e2bfab96"' in markup


def test_components_have_no_raw_soft_or_outline_badges() -> None:
    """Затронутые компоненты рисуют бейджи через `status_badge`, а не сырой Radix."""
    components = [
        _llm_provider_card(_provider_item()),
        _review_card(_review_item()),
        shared_page(),
    ]

    for component in components:
        assert _raw_soft_badges(component) == [], component


def test_local_nav_containers_are_marked_for_scrollspy() -> None:
    """Контейнеры якорных навигаций помечены `data-anchor-nav`, ссылки остаются `#...`."""
    assert '"data-anchor-nav":"true"' in _markup(_settings_content())
    history_markup = _markup(_history_content())
    assert '"data-anchor-nav":"true"' in history_markup
    assert 'to:"#history-runs"' in history_markup
