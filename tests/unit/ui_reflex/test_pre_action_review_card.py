"""Карточка HITL показывает вердикт предварительного ревью, не ломая старые поля."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import UTC, datetime

from src.application.approvals.dto import Decision, Proposal, ProposalStatus
from src.ui_reflex.api.view import _approval_dto, _reducer_card
from src.ui_reflex.chat.components_approvals import _review_block
from src.ui_reflex.projection.workspace import approval_view, decision_history_view

_NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
_AFTER = '{"query": "release notes"}'
_EVIDENCE = {
    'kind': 'mcp_tool',
    'tool': 'mcp__demo__lookup',
    'passed': True,
    'review': {
        'tool_call_id': 'call-1',
        'tool_name': 'mcp__demo__lookup',
        'fingerprint': 'f' * 64,
        'reviewer': 'researcher',
        'verdict': 'RISK',
        'status': 'risk',
        'findings': ['Не подтверждён аргумент запроса', 'Нужна ссылка на источник'],
        'evidence_refs': ['memory:MEMORY.md@rev2'],
        'revision': 0,
        'max_revisions': 1,
        'after_sha256': hashlib.sha256(_AFTER.strip().encode()).hexdigest(),
    },
}


def _proposal() -> Proposal:
    return Proposal(
        proposal_id='prop-1',
        run_id='run-1',
        conversation_id='conv-1',
        user_id='user-1',
        profile_id='profile-1',
        section='mcp_tool',
        before_text='',
        after_text=_AFTER,
        rationale='Уточняю аргументы вызова.',
        base_version=2,
        proposal_hash='a' * 32,
        status=ProposalStatus.PENDING,
        evidence=_EVIDENCE,
        created_at=_NOW,
        updated_at=_NOW,
    )


def test_approval_card_exposes_review_verdict_and_findings() -> None:
    """Вердикт и замечания доходят до карточки и помечены относящимися к текущему тексту."""
    card = approval_view(_proposal(), locale='ru')

    assert card['review_verdict'] == 'RISK'
    assert card['review_status'] == 'risk'
    assert 'Не подтверждён аргумент запроса' in card['review_findings']
    assert card['review_evidence_refs'] == 'memory:MEMORY.md@rev2'
    assert card['review_applies_to_current'] == '1'


def test_wire_card_carries_review_fields_only_when_present() -> None:
    """Поля ревью добавляются в карточку чата и DTO view, старый набор полей сохраняется."""
    proposal = _proposal()
    card = _reducer_card(proposal, locale='ru')
    dto = _approval_dto(card, proposal_id=proposal.proposal_id, locale='ru')

    assert dto['review_verdict'] == 'RISK'
    assert 'Не подтверждён аргумент запроса' in dto['review_findings']
    assert dto['review_applies_to_current'] is True

    plain = replace(proposal, evidence={'kind': 'mcp_tool', 'tool': 'mcp__demo__lookup', 'passed': True})
    plain_card = approval_view(plain, locale='ru')
    plain_dto = _approval_dto(_reducer_card(plain, locale='ru'), proposal_id=plain.proposal_id, locale='ru')
    assert 'review_verdict' not in plain_card
    assert 'review_verdict' not in plain_dto


def test_decision_history_marks_edited_decision_as_previous_version() -> None:
    """Пользовательская правка не наследует вердикт: история помечает версию прежней."""
    proposal = _proposal()
    edited = Decision(
        decision_id='dec-1',
        proposal_id=proposal.proposal_id,
        actor_id='user-1',
        decision='approve',
        edited_after_text='Текст с пользовательской правкой.',
    )
    history = decision_history_view(proposal, decision=edited, locale='ru')

    assert history['review_verdict'] == 'RISK'
    assert history['review_applies_to_current'] == '0'


def test_review_block_renders_verdict_and_findings() -> None:
    """Компонент карточки строит блок ревью без ошибок и помечает его data-атрибутом."""
    component = _review_block(
        {
            'review_verdict': 'RISK',
            'review_status': 'risk',
            'review_findings': 'Не подтверждён аргумент запроса',
            'review_applies_to_current': '1',
        }
    )
    markup = str(component.render())

    assert 'data-approval-review' in markup
    assert 'RISK' in markup
