"""Unit-тесты read-only `scripts/ops/schema_perf.py` без живой БД."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
import scripts.ops.schema_perf as perf

if TYPE_CHECKING:
    from collections.abc import Sequence


def _explain_payload(planning: float, execution: float) -> str:
    return json.dumps([{'Plan': {}, 'Planning Time': planning, 'Execution Time': execution}])


def test_query_registry_is_read_only_and_covers_required_areas() -> None:
    """Реестр запросов — только SELECT/EXPLAIN по readiness, checkpoint, store и retention."""
    names = {spec.name for spec in perf.QUERIES}
    assert names == {
        'readiness_required_tables',
        'checkpoint_lookup',
        'store_lookup',
        'retention_run_events_scan',
    }
    forbidden = ('INSERT ', 'UPDATE ', 'DELETE ', 'DROP ', 'ALTER ', 'CREATE ', 'TRUNCATE ')
    for spec in perf.QUERIES:
        upper = spec.sql.upper()
        assert upper.startswith('SELECT ')
        assert all(word not in upper for word in forbidden)
        assert 'EXPLAIN' in perf._explain_sql(spec).upper()
        assert perf._explain_sql(spec).startswith('EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ')
    readiness = next(spec for spec in perf.QUERIES if spec.name == 'readiness_required_tables')
    for table in ('app.runs', 'app.schema_migrations', 'langgraph.checkpoints', 'langgraph.store'):
        assert table in readiness.sql


def test_parse_explain_payload_accepts_json_text_and_list() -> None:
    """Ответ EXPLAIN парсится из строки или уже декодированного JSON."""
    assert perf._parse_explain_payload(_explain_payload(1.5, 2.5)) == (1.5, 2.5)
    assert perf._parse_explain_payload([{'Planning Time': 0.4, 'Execution Time': 3.2}]) == (0.4, 3.2)
    assert perf._parse_explain_payload({'Planning Time': 1.0, 'Execution Time': 9.0}) == (1.0, 9.0)


@pytest.mark.parametrize('payload', [None, [], '{}', [{'Planning Time': 1.0}], [{'Execution Time': 'bad'}]])
def test_parse_explain_payload_rejects_broken_json(payload: Any) -> None:
    with pytest.raises(perf.PerfError):
        perf._parse_explain_payload(payload)


def test_percentile_and_aggregate_follow_nearest_rank() -> None:
    assert perf.percentile([], 0.5) == 0.0
    assert perf.percentile([10.0], 0.95) == 10.0
    assert perf.percentile([10.0, 20.0], 0.5) == 10.0
    assert perf.percentile([10.0, 20.0], 0.95) == 20.0
    summary = perf.aggregate_ms([1.0, 2.0, 3.0, 4.0])
    assert summary == {'min': 1.0, 'mean': 2.5, 'p50': 2.0, 'p95': 4.0, 'max': 4.0}
    assert perf.aggregate_ms([]) == {'min': 0.0, 'mean': 0.0, 'p50': 0.0, 'p95': 0.0, 'max': 0.0}


class _FakeCursor:
    def __init__(self, payloads: Sequence[str]) -> None:
        self._payloads = list(payloads)
        self.calls: list[tuple[str, Any]] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def execute(self, sql: str, params: Any = None) -> None:
        self.calls.append((sql, params))

    def fetchone(self) -> tuple[str]:
        return (self._payloads.pop(0),)


def test_explain_once_uses_analyze_buffers_and_passes_params() -> None:
    cursor = _FakeCursor([_explain_payload(1.2, 3.4)])
    spec = perf.QuerySpec('lookup', 'SELECT 1 WHERE %s = %s', ('a', 'b'))

    planning, execution = perf._explain_once(cursor, spec)

    assert (planning, execution) == (1.2, 3.4)
    sql, params = cursor.calls[0]
    assert sql == 'EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) SELECT 1 WHERE %s = %s'
    assert params == ('a', 'b')


class _FakeConnection:
    def __init__(self, payloads: Sequence[str]) -> None:
        self.read_only = False
        self.cursor_obj = _FakeCursor(payloads)
        self.closed = False

    def __enter__(self) -> _FakeConnection:
        return self

    def __exit__(self, *_: object) -> None:
        self.closed = True

    def cursor(self) -> _FakeCursor:
        return self.cursor_obj


def test_collect_timings_sets_read_only_and_repeats(monkeypatch: pytest.MonkeyPatch) -> None:
    payloads = [_explain_payload(1.0, 2.0), _explain_payload(1.0, 4.0)]
    connection = _FakeConnection(payloads)
    monkeypatch.setattr(perf.psycopg, 'connect', lambda *args, **kwargs: connection)
    spec = perf.QuerySpec('readiness_required_tables', 'SELECT 1')

    timings = perf.collect_timings('postgresql://u:p@db/app', queries=(spec,), repeats=2)

    assert connection.read_only is True
    assert connection.closed is True
    assert len(connection.cursor_obj.calls) == 2
    assert timings == {
        'readiness_required_tables': {
            'planning_ms': [1.0, 1.0],
            'execution_ms': [2.0, 4.0],
        }
    }


def test_build_report_marks_synthetic_and_aggregates() -> None:
    report = perf.build_report(
        {'q': {'planning_ms': [1.0, 2.0], 'execution_ms': [10.0, 20.0]}},
        repeats=2,
        generated_at='2026-12-21T00:00:00+00:00',
    )

    assert report['synthetic'] is True
    assert report['generated_at'] == '2026-12-21T00:00:00+00:00'
    assert report['queries']['q']['planning_ms']['p50'] == 1.0
    assert report['queries']['q']['execution_ms']['p95'] == 20.0


def test_resolve_dsn_uses_env_or_flag_but_not_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('SCHEMA_PERF_DATABASE_URL', raising=False)
    monkeypatch.setenv('DATABASE_URL', 'postgresql://dev:dev@db:5432/dev')
    with pytest.raises(perf.PerfError, match='SCHEMA_PERF_DATABASE_URL'):
        perf._resolve_dsn(None)
    assert perf._resolve_dsn('postgresql://explicit@db/app') == 'postgresql://explicit@db/app'
    monkeypatch.setenv('SCHEMA_PERF_DATABASE_URL', 'postgresql://env@db/app')
    assert perf._resolve_dsn(None) == 'postgresql://env@db/app'


def test_missing_dsn_exits_2_and_names_env_without_leaking(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv('SCHEMA_PERF_DATABASE_URL', raising=False)
    monkeypatch.setenv('DATABASE_URL', 'postgresql://secret:secret@db/app')

    assert perf.main([]) == 2
    captured = capsys.readouterr()
    assert 'SCHEMA_PERF_DATABASE_URL' in captured.err
    assert 'postgresql://secret' not in captured.err
    assert captured.out == ''


def test_threshold_controls_exit_code_and_report_shape(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    report = {
        'synthetic': True,
        'generated_at': '2026-12-21T00:00:00+00:00',
        'repeats': 1,
        'queries': {'q': {'planning_ms': {'p50': 1.0, 'p95': 1.0}, 'execution_ms': {'p50': 15.0, 'p95': 15.0}}},
    }
    monkeypatch.setattr(perf, 'collect_report', lambda *args, **kwargs: json.loads(json.dumps(report)))

    assert perf.main(['--dsn', 'postgresql://u:p@db/app', '--max-p95-ms', '10']) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload['synthetic'] is True
    assert payload['max_p95_ms'] == 10.0
    assert payload['violations'][0]['query'] == 'q'

    monkeypatch.setattr(perf, 'collect_report', lambda *args, **kwargs: json.loads(json.dumps(report)))
    assert perf.main(['--dsn', 'postgresql://u:p@db/app', '--max-p95-ms', '20']) == 0
    assert json.loads(capsys.readouterr().out)['violations'] == []


def test_db_error_is_sanitized_on_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    dsn = 'postgresql://perf:super-secret@127.0.0.1:5432/sisyphus'
    monkeypatch.setenv('SCHEMA_PERF_DATABASE_URL', dsn)

    def _fail(*args: object, **kwargs: object) -> dict[str, Any]:
        del args, kwargs
        raise perf.PerfError(f'не удалось подключиться к {dsn}')

    monkeypatch.setattr(perf, 'collect_report', _fail)

    assert perf.main([]) == 2
    captured = capsys.readouterr()
    assert 'PerfError' in captured.err
    assert 'super-secret' not in captured.err
    assert dsn not in captured.err
    assert captured.out == ''


@pytest.mark.parametrize('argv', [['--repeats', '0'], ['--repeats', '-1'], ['--max-p95-ms', '-1']])
def test_invalid_cli_arguments_are_rejected(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        perf._parse_args(argv)
    assert excinfo.value.code == 2
