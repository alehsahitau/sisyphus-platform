"""Общий каркас предложений на всех поверхностях: чат, «Сегодня», «Проверка», история."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import reflex as rx

from src.ui_reflex.blocks.proposals import proposal_card
from src.ui_reflex.chat.components_approvals import _approval_card
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.surfaces import SURFACE_PANEL, SURFACE_PLAIN_PANEL, surface_style
from src.ui_reflex.design.tokens import ELEVATION
from src.ui_reflex.workspace.components.history import _decision_row, _history_content
from src.ui_reflex.workspace.components.review import _review_card
from src.ui_reflex.workspace.components.today import _queue_card

_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')
_ROOT = Path(__file__).resolve().parents[3]
_KINDS = ('generic_edit', 'mcp_tool', 'support_issue')
_CONSEQUENCE_KINDS = ('mcp_tool', 'support_issue')


def _markup(component: Any) -> str:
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


def _item(kind: str) -> dict[str, Any]:
    """Строка предложения со всеми полями, которые читают три адаптера."""
    return {
        'proposal_id': 'p1',
        'kind': kind,
        'kind_label': 'вид',
        'tool': 'send_message',
        'section': 'summary',
        'base_version': 'v1',
        'rationale': 'причина',
        'before_text': 'Старое слово.',
        'after_text': 'Новое слово.',
        'origin_subagent': '',
        'issue_title': 'Broken button',
        'issue_repo': 'owner/repo',
        'issue_labels': 'bug',
        'diff_before': [{'kind': 'delete', 'text': 'Старое'}, {'kind': 'equal', 'text': ' слово.'}],
        'diff_after': [{'kind': 'insert', 'text': 'Новое'}, {'kind': 'equal', 'text': ' слово.'}],
        'conversation_id': 'c1',
        'run_id': 'r1',
        'created_at': '15.11 06:00',
        'created_at_iso': '2026-11-15T06:00:00+00:00',
        'decided_at': '15.11 07:00',
        'decided_at_iso': '2026-11-15T07:00:00+00:00',
        'is_pending': '1',
        'status_label': 'ждёт',
    }


@pytest.mark.parametrize('kind', _KINDS)
def test_chat_card_uses_shared_proposal_frame(kind: str) -> None:
    """Чат показывает тело по виду, последствие и переход в проверку."""
    markup = _markup(_approval_card(_item(kind), state=ChatState))

    assert '"data-approval-card":"true"' in markup
    assert '"data-action":"open-review"' in markup
    assert '"data-proposal":"p1"' in markup
    assert 'to:"/review/p1"' in markup
    assert 'chat.approval.approve' in markup
    assert 'chat.approval.reject' in markup
    if kind in _CONSEQUENCE_KINDS:
        assert '"data-approval-consequence":"true"' in markup
        assert f'"data-approval-kind":"{kind}"' in markup
        assert f'chat.approval.consequence.{kind}' in markup


@pytest.mark.parametrize('kind', _KINDS)
def test_today_queue_card_uses_shared_proposal_frame(kind: str) -> None:
    """Очередь «Сегодня» показывает тот же вид предложения и свои ссылки."""
    markup = _markup(_queue_card(_item(kind)))

    assert '"data-proposal":"p1"' in markup
    assert '"data-action":"open-review"' in markup
    assert 'to:"/review/p1"' in markup
    assert '"data-action":"open-run"' in markup
    assert 'to:"/chat/c1"' in markup
    assert 'today.approve' in markup
    assert 'today.reject' in markup


@pytest.mark.parametrize('kind', _KINDS)
def test_review_card_uses_shared_proposal_frame(kind: str) -> None:
    """Экран проверки рисует тело по виду и подтверждаемые действия."""
    markup = _markup(_review_card(_item(kind)))

    assert '"data-review":"p1"' in markup
    assert '"data-review-action":"approve"' in markup
    assert '"data-review-action":"reject"' in markup
    assert '"data-review-action":"reject-confirm"' in markup
    assert '"data-review-action":"back-to-chat"' in markup
    assert '"data-proposal":"p1"' in markup


@pytest.mark.parametrize(
    ('kind', 'chat_key', 'today_key', 'review_key'),
    [
        ('mcp_tool', 'chat.approval.call_args', 'today.call_args', 'workspace.review.call_args'),
        ('support_issue', 'chat.approval.issue_body', 'today.call_args', 'workspace.review.call_args'),
    ],
)
def test_each_surface_renders_its_kind_body(
    kind: str,
    chat_key: str,
    today_key: str,
    review_key: str,
) -> None:
    """Тело по виду предложения не подменяется diff'ом у чужих видов."""
    item = _item(kind)

    assert chat_key in _markup(_approval_card(item, state=ChatState))
    assert today_key in _markup(_queue_card(item))
    assert review_key in _markup(_review_card(item))


def test_history_decision_row_links_to_review_and_keeps_anchors() -> None:
    """«История» ведёт из строки решения в проверку и держит якорную навигацию."""
    history = _markup(_history_content())
    decision = _markup(
        _decision_row(
            {
                'proposal_id': 'p1',
                'kind_label': 'правка',
                'section': 'summary',
                'rationale': 'причина',
                'conversation_id': 'c1',
                'created_at_iso': '2026-11-15T06:00:00+00:00',
                'decided_at': '',
                'decided_at_iso': '',
                'is_pending': '1',
                'status_label': 'ждёт',
            }
        )
    )

    assert '"data-proposal":"p1"' in decision
    assert '"data-action":"open-review"' in decision
    assert 'data-anchor-nav' in history


def test_proposal_card_style_replaces_base_surface_props() -> None:
    """Явный рецепт задаёт props целиком: плоская карточка не наследует тень."""
    plain = proposal_card(rx.text('тело'), style=surface_style(SURFACE_PLAIN_PANEL))
    panel = proposal_card(rx.text('тело'), style=surface_style(SURFACE_PANEL))
    default = proposal_card(rx.text('тело'))

    plain_css = ' '.join(
        str(prop) for prop in plain.render()['props'] if isinstance(prop, str) and prop.startswith('css:')
    )
    panel_css = ' '.join(
        str(prop) for prop in panel.render()['props'] if isinstance(prop, str) and prop.startswith('css:')
    )
    default_css = ' '.join(
        str(prop) for prop in default.render()['props'] if isinstance(prop, str) and prop.startswith('css:')
    )

    assert 'boxShadow' not in plain_css
    assert 'boxShadow' in panel_css
    assert ELEVATION.card in panel_css
    assert 'boxShadow' in default_css


def test_screens_compose_shared_proposals_block() -> None:
    """Карточки экранов собраны из `blocks.proposals`; межэкранных импортов нет."""
    sources = {
        path.name: path.read_text(encoding='utf-8')
        for path in (
            _ROOT / 'src' / 'ui_reflex' / 'chat' / 'components_approvals.py',
            _ROOT / 'src' / 'ui_reflex' / 'workspace' / 'components' / 'today.py',
            _ROOT / 'src' / 'ui_reflex' / 'workspace' / 'components' / 'review.py',
        )
    }
    for name, source in sources.items():
        assert 'blocks.proposals' in source, name
    assert 'workspace.components.today' not in sources['review.py']
    assert 'components.today' not in sources['review.py']
