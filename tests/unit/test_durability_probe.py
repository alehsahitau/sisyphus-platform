"""Пороги, бэкап и exit-коды `scripts/ops/durability_probe.py` без живой БД."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
import scripts.ops.durability_probe as probe
from scripts.ops.durability_probe import Limits, ProbeSnapshot, build_report, build_violations, determine_exit_code

if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any

_NOW = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)


def _snapshot(
    *,
    replication: dict[str, object] | None = None,
    archiving: dict[str, object] | None = None,
    backup: dict[str, object] | None = None,
    autovacuum: dict[str, object] | None = None,
) -> ProbeSnapshot:
    return ProbeSnapshot(
        database={'role': 'primary', 'in_recovery': False},
        replication=replication,
        archiving=archiving
        if archiving is not None
        else {'archive_mode': 'off', 'failed_count': 0, 'last_archive_age_seconds': None},
        backup=backup if backup is not None else {'age_hours': 1.0},
        sessions={'connections': 5, 'idle_in_transaction': 0},
        autovacuum=autovacuum if autovacuum is not None else {'max_dead_tuples': 0, 'table': None},
    )


def _limits(**overrides: object) -> Limits:
    values: dict[str, object] = {
        'max_lag_seconds': 30.0,
        'backup_max_age_hours': 24.0,
        'max_dead_tuples': 100,
        'archive_max_age_seconds': 3600.0,
        'require_replica': False,
    }
    values.update(overrides)
    return Limits(**values)


class _SeqCursor:
    def __init__(self, rows: list[tuple[object, ...]]) -> None:
        self._rows = rows

    def execute(self, sql: str, params: object = None) -> None:
        del sql, params

    def fetchone(self) -> tuple[object, ...]:
        return self._rows.pop(0)


def _cursor(*rows: tuple[object, ...]) -> Any:
    return _SeqCursor(list(rows))


def test_collect_sections_parse_rows() -> None:
    replication = probe._collect_replication(_cursor((1, 1, 1024, 2.5)))
    assert replication == {
        'replicas': 1,
        'streaming': 1,
        'max_lag_bytes': 1024,
        'max_lag_seconds': 2.5,
    }
    assert probe._collect_replication(_cursor((0, 0, None, None))) is None

    archived = datetime(2026, 11, 9, 11, 0, tzinfo=UTC)
    archiving = probe._collect_archiving(_cursor(('on', archived, None, 2, 120.5)))
    assert archiving['archive_mode'] == 'on'
    assert archiving['last_archived_time'] == archived.isoformat()
    assert archiving['failed_count'] == 2
    assert archiving['last_archive_age_seconds'] == 120.5

    sessions = probe._collect_sessions(_cursor((5, 2, 2, 1, 0.75, 100)))
    assert sessions == {
        'connections': 5,
        'active': 2,
        'idle': 2,
        'idle_in_transaction': 1,
        'longest_query_seconds': 0.75,
        'max_connections': 100,
        'pool_utilization': 0.05,
    }

    autovacuum = probe._collect_autovacuum(
        _cursor(
            (150, archived, 3600.0),
            ('app.run_events', 150, archived),
            (1, 10),
        )
    )
    assert autovacuum == {
        'max_dead_tuples': 150,
        'table': 'app.run_events',
        'oldest_last_autovacuum': archived.isoformat(),
        'oldest_autovacuum_age_seconds': 3600.0,
        'running_vacuums': 1,
        'dead_tuples_in_progress': 10,
    }


def test_scan_backup_uses_newest_dump(tmp_path: Path) -> None:
    old = tmp_path / 'sisyphus_20260101T000000Z.dump'
    fresh = tmp_path / 'sisyphus_20261109T110000Z.dump'
    other = tmp_path / 'notes.dump'
    old.write_bytes(b'old')
    fresh.write_bytes(b'new')
    other.write_bytes(b'other')
    old_time = (_NOW - timedelta(hours=48)).timestamp()
    fresh_time = (_NOW - timedelta(hours=1)).timestamp()
    os.utime(old, (old_time, old_time))
    os.utime(fresh, (fresh_time, fresh_time))

    result = probe.scan_backup(tmp_path, now=_NOW)

    assert result['newest'] == fresh.name
    assert result['files'] == 2
    assert result['age_hours'] == pytest.approx(1.0, abs=0.01)


def test_scan_backup_reports_missing_directory(tmp_path: Path) -> None:
    result = probe.scan_backup(tmp_path / 'absent', now=_NOW)
    assert result['newest'] is None
    assert result['age_hours'] is None
    assert result['files'] == 0


def test_missing_backup_is_a_violation() -> None:
    violations = build_violations(_snapshot(backup={'age_hours': None}), _limits())
    assert [item['metric'] for item in violations] == ['backup.age_hours']


def test_stale_backup_is_a_violation_but_fresh_is_not() -> None:
    assert build_violations(_snapshot(backup={'age_hours': 24.0}), _limits()) == []
    violations = build_violations(_snapshot(backup={'age_hours': 24.1}), _limits())
    assert [item['metric'] for item in violations] == ['backup.age_hours']


def test_replication_lag_threshold_and_missing_replica() -> None:
    replica: dict[str, object] = {'replicas': 1, 'max_lag_seconds': 45.0}
    assert [item['metric'] for item in build_violations(_snapshot(replication=replica), _limits())] == [
        'replication.max_lag_seconds'
    ]
    assert build_violations(_snapshot(replication={'replicas': 1, 'max_lag_seconds': 30.0}), _limits()) == []
    assert build_violations(_snapshot(replication=None), _limits()) == []
    assert [
        item['metric'] for item in build_violations(_snapshot(replication=None), _limits(require_replica=True))
    ] == ['replication.missing']


def test_archive_failures_and_staleness_apply_only_when_archive_is_on() -> None:
    off: dict[str, object] = {'archive_mode': 'off', 'failed_count': 3, 'last_archive_age_seconds': None}
    assert build_violations(_snapshot(archiving=off), _limits()) == []

    failed: dict[str, object] = {'archive_mode': 'on', 'failed_count': 1, 'last_archive_age_seconds': 10.0}
    assert [item['metric'] for item in build_violations(_snapshot(archiving=failed), _limits())] == [
        'archiving.failed_count'
    ]

    never: dict[str, object] = {'archive_mode': 'on', 'failed_count': 0, 'last_archive_age_seconds': None}
    assert [item['metric'] for item in build_violations(_snapshot(archiving=never), _limits())] == [
        'archiving.last_archive_age_seconds'
    ]

    stale: dict[str, object] = {'archive_mode': 'on', 'failed_count': 0, 'last_archive_age_seconds': 3601.0}
    assert [item['metric'] for item in build_violations(_snapshot(archiving=stale), _limits())] == [
        'archiving.last_archive_age_seconds'
    ]


def test_dead_tuple_threshold() -> None:
    assert build_violations(_snapshot(autovacuum={'max_dead_tuples': 100}), _limits()) == []
    violations = build_violations(
        _snapshot(autovacuum={'max_dead_tuples': 101, 'table': 'app.run_events'}),
        _limits(),
    )
    assert violations == [
        {
            'metric': 'autovacuum.max_dead_tuples',
            'value': 101,
            'limit': 100,
            'relation': 'app.run_events',
            'reason': 'мёртвых строк больше порога',
        }
    ]


def test_build_report_sets_status_and_exit_code() -> None:
    ok = build_report(_snapshot(backup={'age_hours': 1.0}), _limits(), generated_at=_NOW)
    assert ok['status'] == 'ok'
    assert determine_exit_code(ok['violations']) == 0

    bad = build_report(_snapshot(backup={'age_hours': 30.0}), _limits(), generated_at=_NOW)
    assert bad['status'] == 'violation'
    assert determine_exit_code(bad['violations']) == 1
    assert determine_exit_code([], had_error=True) == 2


def test_missing_dsn_is_actionable(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv('DURABILITY_DATABASE_URL', raising=False)
    monkeypatch.delenv('DATABASE_URL', raising=False)

    assert probe.main([]) == 2
    captured = capsys.readouterr()
    assert 'DURABILITY_DATABASE_URL' in captured.err
    assert captured.out == ''


def test_invalid_threshold_env_is_rejected(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv('MAX_DEAD_TUPLES', 'many')

    assert probe.main([]) == 2
    assert 'MAX_DEAD_TUPLES' in capsys.readouterr().err


def test_main_returns_one_on_violation(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv('DURABILITY_DATABASE_URL', 'postgresql://example/db')
    monkeypatch.setattr(probe, 'collect_snapshot', lambda *args, **kwargs: _snapshot(backup={'age_hours': 48.0}))

    assert probe.main(['--backup-max-age-hours', '24']) == 1
    report = json.loads(capsys.readouterr().out)
    assert report['status'] == 'violation'
    assert report['violations'][0]['metric'] == 'backup.age_hours'


def test_main_sanitizes_dsn_and_password_on_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ошибка probe не печатает DSN и пароль в stderr."""
    dsn = 'postgresql://user:super-secret@127.0.0.1:5432/sisyphus'
    monkeypatch.setenv('DURABILITY_DATABASE_URL', dsn)
    monkeypatch.delenv('DATABASE_URL', raising=False)

    def _fail(*args: object, **kwargs: object) -> ProbeSnapshot:
        del args, kwargs
        raise probe.ProbeError(f'ошибка сбора {dsn}')

    monkeypatch.setattr(probe, 'collect_snapshot', _fail)

    assert probe.main([]) == 2
    captured = capsys.readouterr()
    assert 'ProbeError' in captured.err
    assert 'super-secret' not in captured.err
    assert dsn not in captured.err
    assert captured.out == ''
