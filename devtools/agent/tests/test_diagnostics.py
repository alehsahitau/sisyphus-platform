"""Диагностика запуска и санитизированный bundle."""

from __future__ import annotations

import json
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from sisyphus_devtools import db, diagnostics


@contextmanager
def _fake_connection() -> Any:
    yield object()


def test_diagnose_reports_technical_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, 'open_connection', _fake_connection)
    monkeypatch.setattr(
        db,
        'run_snapshot',
        lambda _c, _r: {
            'run_id': 'r1',
            'status': 'failed',
            'attempt': 1,
            'last_seq': 7,
            'error_code': 'provider_unavailable',
            'leased': False,
            'lease_expires_at': None,
            'cancel_requested_at': None,
            'created_at': None,
            'updated_at': None,
            'started_at': None,
            'finished_at': None,
        },
    )
    monkeypatch.setattr(db, 'run_metrics', lambda _c, _r: {'provider': 'openai', 'model': 'm1'})
    monkeypatch.setattr(db, 'event_stats', lambda _c, _r: [{'kind': 'run.failed', 'events': 1}])
    monkeypatch.setattr(db, 'proposal_stats', lambda _c, _r: [])
    result = diagnostics.diagnose('r1')
    assert result.status == 'ok'
    assert result.details['status'] == 'failed'
    assert result.details['events'][0]['kind'] == 'run.failed'
    assert 'messages' not in json.dumps(result.details)


def test_diagnose_skips_missing_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(db, 'open_connection', _fake_connection)
    monkeypatch.setattr(db, 'run_snapshot', lambda _c, _r: None)
    result = diagnostics.diagnose('absent')
    assert (result.status, result.reason) == ('skipped', 'run_not_found')


def test_diagnose_blocks_without_db(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> Any:
        raise db.DatabaseUnavailableError('DATABASE_URL не задан')

    monkeypatch.setattr(db, 'open_connection', boom)
    result = diagnostics.diagnose('r1')
    assert (result.status, result.reason) == ('blocked', 'db_unavailable')


def test_bundle_is_sanitized_zip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        'run': {'run_id': 'r1', 'status': 'failed', 'owner': 'user@example.com'},
        'environment': {'tools': {'uv': '/usr/bin/uv'}},
        'phoenix': {'reachable': False},
    }
    monkeypatch.setattr(diagnostics, '_bundle_payload', lambda _r: payload)
    result = diagnostics.bundle('r1', output_dir=tmp_path)
    assert result.status == 'ok'
    archive = Path(result.artifacts[0].replace('~', str(Path.home()), 1))
    assert archive.is_file()
    with zipfile.ZipFile(archive) as bundle:
        body = bundle.read('bundle.json').decode('utf-8')
        manifest = json.loads(bundle.read('manifest.json'))
    assert 'user@example.com' not in body
    assert '<email>' in body
    assert manifest['excludes']
    assert result.details['manifest']['sha256'] == manifest['sha256']
