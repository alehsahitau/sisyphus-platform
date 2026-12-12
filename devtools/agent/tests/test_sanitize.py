"""Санитизация убирает PII, токены и DSN из артефактов."""

from __future__ import annotations

from sisyphus_devtools.sanitize import sanitize, sanitize_text


def test_email_and_phone_redacted() -> None:
    text = 'кандидат ivan.petrov@example.com, телефон +7 (999) 123-45-67'
    cleaned = sanitize_text(text)
    assert 'ivan.petrov@example.com' not in cleaned
    assert '123-45-67' not in cleaned
    assert '<email>' in cleaned
    assert '<phone>' in cleaned


def test_tokens_and_dsn_redacted() -> None:
    text = 'Bearer abcdefghijklmnop api_key=sk-test-123456789 DATABASE_URL=postgresql://u:p@h/db'
    cleaned = sanitize_text(text)
    for secret in ('abcdefghijklmnop', 'sk-test-123456789', 'u:p@h'):
        assert secret not in cleaned


def test_nested_structure_sanitized() -> None:
    payload = {'run': {'owner': 'a@b.co'}, 'events': [{'note': 'token=secret-value'}]}
    cleaned = sanitize(payload)
    assert cleaned['run']['owner'] == '<email>'
    assert 'secret-value' not in cleaned['events'][0]['note']


def test_long_string_truncated() -> None:
    cleaned = sanitize_text('x' * 5000)
    assert len(cleaned) < 2100
    assert cleaned.endswith('<truncated>')
