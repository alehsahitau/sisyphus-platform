"""Детерминированная политика P0 и non-P0 allowlist AdaptiveAutonomy."""

from __future__ import annotations

import pytest

from src.application.autonomy.policy import (
    FAMILY_MCP,
    autonomy_policy_for_proposal,
    evaluate_autonomy_policy,
    is_autonomy_eligible,
)
from src.domain.autonomy import AutonomyPriority


@pytest.mark.parametrize(
    ('kind', 'section', 'reason'),
    [
        ('support_issue', 'support_issue', 'support_issue'),
        ('support_issue', 'mcp_tool', 'support_issue'),
        ('mcp_tool', 'support_issue', 'support_issue'),
        ('mcp_tool', 'other', 'mcp_metadata_mismatch'),
        ('', 'mcp_tool', 'mcp_metadata_mismatch'),
        ('unknown_kind', 'mcp_tool', 'mcp_metadata_mismatch'),
        ('unknown_kind', 'other', 'unknown_section'),
        ('execute', '', 'unknown_kind'),
        ('execute', 'other', 'unknown_section'),
        ('', '', 'unknown_kind'),
    ],
)
def test_p0_hard_hitl_for_support_unknown_and_mismatched_metadata(
    kind: str,
    section: str,
    reason: str,
) -> None:
    """Обращения в поддержку, неизвестные виды/секции и несогласованные метаданные — P0."""
    decision = evaluate_autonomy_policy(proposal_kind=kind, section=section, tool_name='mcp__srv__lookup')

    assert decision.priority is AutonomyPriority.P0
    assert decision.eligible is False
    assert is_autonomy_eligible(decision) is False
    assert decision.reason == reason


def test_empty_kind_is_fail_closed_and_not_defaulted_to_allowlist() -> None:
    """Пустой вид не подменяется allowlist-видом по умолчанию."""
    decision = evaluate_autonomy_policy(proposal_kind='', section='')

    assert decision.priority is AutonomyPriority.P0
    assert decision.eligible is False
    assert decision.kind == ''
    assert decision.reason == 'unknown_kind'


def test_mcp_read_and_write_are_non_p0_allowlist() -> None:
    """MCP read/write с известным риском разрешены политикой (режим проверяет гейт)."""
    read = evaluate_autonomy_policy(
        proposal_kind='mcp_tool',
        section='mcp_tool',
        tool_name='mcp__my_server__lookup',
        evidence={'kind': 'mcp_tool', 'risk': 'read'},
    )
    write = evaluate_autonomy_policy(
        proposal_kind='mcp_tool',
        section='mcp_tool',
        tool_name='mcp__my_server__update_item',
        evidence={'kind': 'mcp_tool', 'risk': 'write'},
    )

    assert (read.priority, read.eligible, read.family, read.risk) == (
        AutonomyPriority.NON_P0,
        True,
        FAMILY_MCP,
        'read',
    )
    assert (write.priority, write.eligible, write.family, write.risk) == (
        AutonomyPriority.NON_P0,
        True,
        FAMILY_MCP,
        'write',
    )


@pytest.mark.parametrize(
    ('tool', 'evidence', 'reason'),
    [
        ('mcp__my_server__delete_item', {'kind': 'mcp_tool', 'risk': 'destructive'}, 'mcp_destructive'),
        ('mcp__my_server__send_email', {'kind': 'mcp_tool', 'risk': 'destructive'}, 'mcp_destructive'),
        ('mcp__my_server__lookup', None, 'mcp_unknown_risk'),
        ('mcp__my_server__update_item', {'kind': 'mcp_tool'}, 'mcp_unknown_risk'),
        ('mcp__my_server__update_item', {'kind': 'mcp_tool', 'risk': 'unknown'}, 'mcp_unknown_risk'),
        ('mcp__', {'kind': 'mcp_tool', 'risk': 'read'}, 'mcp_unknown_tool'),
        ('delete_item', {'kind': 'mcp_tool', 'risk': 'read'}, 'mcp_unknown_tool'),
        ('', {'kind': 'mcp_tool', 'risk': 'read'}, 'mcp_unknown_tool'),
    ],
)
def test_mcp_destructive_or_unknown_tool_is_p0(
    tool: str,
    evidence: dict[str, object] | None,
    reason: str,
) -> None:
    """Destructive, отсутствующий/неизвестный риск и неопознанный MCP-инструмент — всегда P0."""
    decision = evaluate_autonomy_policy(
        proposal_kind='mcp_tool',
        section='mcp_tool',
        tool_name=tool,
        evidence=evidence,
    )

    assert decision.priority is AutonomyPriority.P0
    assert decision.eligible is False
    assert decision.reason == reason


def test_mcp_evidence_risk_is_respected_and_unknown_risk_is_p0() -> None:
    """Явный риск из evidence важнее имени; неизвестный класс — fail-closed P0."""
    destructive = evaluate_autonomy_policy(
        proposal_kind='mcp_tool',
        section='mcp_tool',
        tool_name='mcp__srv__lookup',
        evidence={'kind': 'mcp_tool', 'risk': 'destructive'},
    )
    unknown = evaluate_autonomy_policy(
        proposal_kind='mcp_tool',
        section='mcp_tool',
        tool_name='mcp__srv__lookup',
        evidence={'kind': 'mcp_tool', 'risk': 'maybe'},
    )
    non_string = evaluate_autonomy_policy(
        proposal_kind='mcp_tool',
        section='mcp_tool',
        tool_name='mcp__srv__lookup',
        evidence={'kind': 'mcp_tool', 'risk': 3},
    )
    missing = evaluate_autonomy_policy(
        proposal_kind='mcp_tool',
        section='mcp_tool',
        tool_name='mcp__srv__lookup',
        evidence={'kind': 'mcp_tool'},
    )

    assert (destructive.priority, destructive.reason) == (AutonomyPriority.P0, 'mcp_destructive')
    assert (unknown.priority, unknown.reason) == (AutonomyPriority.P0, 'mcp_unknown_risk')
    assert (non_string.priority, non_string.reason) == (AutonomyPriority.P0, 'mcp_unknown_risk')
    assert (missing.priority, missing.reason, missing.risk) == (AutonomyPriority.P0, 'mcp_unknown_risk', 'unknown')


def test_policy_for_proposal_reads_tool_from_evidence() -> None:
    """Хелпер для proposal берёт имя инструмента и риск из evidence без импорта DTO."""
    decision = autonomy_policy_for_proposal(
        proposal_kind='mcp_tool',
        section='mcp_tool',
        evidence={'kind': 'mcp_tool', 'tool': 'mcp__srv__lookup', 'risk': 'read'},
    )

    assert decision.priority is AutonomyPriority.NON_P0
    assert decision.eligible is True
    assert decision.risk == 'read'

    legacy_pending = autonomy_policy_for_proposal(
        proposal_kind='mcp_tool',
        section='mcp_tool',
        evidence={'kind': 'mcp_tool', 'tool': 'mcp__srv__lookup'},
    )
    assert legacy_pending.priority is AutonomyPriority.P0
    assert legacy_pending.eligible is False
    assert legacy_pending.reason == 'mcp_unknown_risk'
