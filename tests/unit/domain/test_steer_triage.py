"""Доменные значения SmartSteerTriage: обрезка, предпросмотр и отпечаток текста."""

from __future__ import annotations

from src.domain.steer_triage import (
    MAX_STEER_PROPOSAL_PREVIEW_CHARS,
    STEER_TRUNCATION_MARKER,
    SteerBranchProposalStatus,
    SteerTriageOutcome,
    steer_content_fingerprint,
    steer_proposal_preview,
    truncate_for_classifier,
)


def test_outcomes_and_statuses_are_string_enums() -> None:
    """Значения совпадают с SQL CHECK и контрактом UI."""
    assert SteerTriageOutcome.ADDITIVE_HINT.value == 'additive_hint'
    assert SteerTriageOutcome.SIDE_BRANCH.value == 'side_branch'
    assert {item.value for item in SteerBranchProposalStatus} == {
        'pending',
        'accepted',
        'enqueued',
        'dismissed',
        'expired',
    }


def test_truncate_keeps_short_text_and_marks_long_text() -> None:
    """Короткий текст не меняется, длинный получает явный маркер обрезки."""
    assert truncate_for_classifier('  задача  ', 20) == 'задача'
    long_text = 'а' * 25
    truncated = truncate_for_classifier(long_text, 20)
    assert truncated.endswith(STEER_TRUNCATION_MARKER)
    assert len(truncated) == 20 + len(STEER_TRUNCATION_MARKER)
    assert 'б' not in truncated


def test_proposal_preview_collapses_whitespace_and_limits_length() -> None:
    """Предпросмотр сжимает пробелы и обрезает длинный текст с многоточием."""
    assert steer_proposal_preview('  одна\n  строка  ') == 'одна строка'
    long_text = 'слово ' * 100
    preview = steer_proposal_preview(long_text)
    assert preview.endswith('…')
    assert len(preview) <= MAX_STEER_PROPOSAL_PREVIEW_CHARS + 1


def test_content_fingerprint_ignores_edge_whitespace() -> None:
    """Отпечаток совпадает для текста с пробелами по краям."""
    assert steer_content_fingerprint(' текст ') == steer_content_fingerprint('текст')
    assert steer_content_fingerprint('первое') != steer_content_fingerprint('второе')
