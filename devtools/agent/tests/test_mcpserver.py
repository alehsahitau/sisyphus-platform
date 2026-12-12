"""MCP-сервер отдаёт тот же envelope, что CLI."""

from __future__ import annotations

import pytest

from sisyphus_devtools import commands, diagnostics, mcpserver
from sisyphus_devtools.report import Result


def test_doctor_tool_returns_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(commands, 'doctor', lambda: Result(operation='doctor', details={'checks': []}))
    payload = mcpserver.doctor()
    assert payload['status'] == 'ok'
    assert payload['operation'] == 'doctor'


def test_diagnose_tool_passes_run_id(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, str] = {}

    def fake(run_id: str) -> Result:
        seen['run_id'] = run_id
        return Result(operation='run-diagnose', status='skipped', reason='run_not_found')

    monkeypatch.setattr(diagnostics, 'diagnose', fake)
    payload = mcpserver.run_diagnose('r1')
    assert seen['run_id'] == 'r1'
    assert payload['status'] == 'skipped'


def test_clients_validate_tool_single_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        commands,
        'validate_client',
        lambda _client: Result(operation='clients-validate', details={'client': 'claude'}),
    )
    payload = mcpserver.clients_validate('claude')
    assert payload['status'] == 'ok'
    assert payload['details']['client'] == 'claude'


def test_ui_status_tool_reports_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        'sisyphus_devtools.ui_session.status',
        lambda: {'status': 'ok', 'operation': 'ui-status', 'details': {'session': None}},
    )
    payload = mcpserver.ui_status()
    assert payload['status'] == 'ok'
