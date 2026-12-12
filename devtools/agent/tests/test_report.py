"""Контракт JSON-ответа и коды выхода."""

from __future__ import annotations

import json

from sisyphus_devtools.report import EXIT_CODES, Result, worst


def test_envelope_has_required_keys() -> None:
    result = Result(operation='doctor', details={'ok': True})
    payload = result.as_dict()
    assert set(payload) >= {'status', 'operation', 'reason', 'retryable', 'artifacts', 'details'}
    assert payload['status'] == 'ok'
    assert payload['artifacts'] == []
    assert json.dumps(payload, ensure_ascii=False)


def test_exit_codes_distinguish_blocked_and_failed() -> None:
    assert EXIT_CODES['ok'] == 0
    assert EXIT_CODES['warn'] == 0
    assert EXIT_CODES['skipped'] == 0
    assert EXIT_CODES['blocked'] == 2
    assert EXIT_CODES['failed'] == 1


def test_worst_prefers_failure() -> None:
    assert worst(['ok', 'skipped']) == 'skipped'
    assert worst(['ok', 'warn']) == 'warn'
    assert worst(['warn', 'skipped']) == 'warn'
    assert worst(['ok', 'blocked']) == 'blocked'
    assert worst(['blocked', 'failed']) == 'failed'
    assert worst([]) == 'ok'
