"""Сверка SQL источника с каталогом, схемой и retention-зонами платформы."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from devtools.sync.db_check import (
    DirTextSource,
    GitTextSource,
    check_source,
    check_sources,
    collect_platform_schema,
    resolve_git_source,
    scan_platform,
    zone_names,
)
from devtools.sync.errors import SyncConfigError

from tests.unit.devtools.sync_support import commit_files, init_repo

if TYPE_CHECKING:
    from pathlib import Path


def _platform_db(tmp_path: Path) -> Path:
    root = tmp_path / 'platform'
    migrations = root / 'db' / 'migrations' / '010'
    migrations.mkdir(parents=True)
    (root / 'db' / 'catalog.toml').write_text(
        '[[tables]]\nname = "app.runs"\n\n[[tables]]\nname = "app.chat"\n',
        encoding='utf-8',
    )
    (migrations / '010_init.sql').write_text(
        '\n'.join(
            (
                'CREATE TABLE IF NOT EXISTS app.chat (id BIGINT);',
                'CREATE TABLE IF NOT EXISTS app.runs (id BIGINT, created_at TIMESTAMPTZ);',
                'CREATE OR REPLACE VIEW app.run_cost AS SELECT 1;',
                'DROP VIEW IF EXISTS app.old_view;',
                'CREATE UNIQUE INDEX IF NOT EXISTS idx_runs_created ON app.runs (created_at);',
                'CREATE OR REPLACE FUNCTION maintenance.purge_old() RETURNS void AS $$ BEGIN END; $$ LANGUAGE plpgsql;',
            )
        )
        + '\n',
        encoding='utf-8',
    )
    maintenance = root / 'db' / 'maintenance'
    maintenance.mkdir(parents=True)
    (maintenance / '060_retention_lag.sql').write_text(
        "SELECT 'runs'::TEXT AS zone\nUNION ALL SELECT 'sessions'::TEXT\n",
        encoding='utf-8',
    )
    return root


def test_collect_platform_schema_collects_catalog_sql_and_zones(tmp_path: Path) -> None:
    platform = _platform_db(tmp_path)

    schema = collect_platform_schema(platform)

    assert schema.tables == frozenset({'app.runs', 'app.chat'})
    assert schema.views == frozenset({'app.run_cost', 'app.old_view'})
    assert schema.indexes == frozenset({'idx_runs_created'})
    assert schema.functions == frozenset({'maintenance.purge_old'})
    assert schema.zones == frozenset({'runs', 'sessions'})
    assert schema.files_scanned == 2
    assert scan_platform(platform) == schema
    assert zone_names("SELECT 'alpha'::TEXT, 'beta'::text AS zone") == frozenset({'alpha', 'beta'})


def test_check_sources_reports_missing_entities_and_platform_zones(tmp_path: Path) -> None:
    platform = _platform_db(tmp_path)
    snapshot = tmp_path / 'snapshot'
    maintenance = snapshot / 'db' / 'maintenance'
    maintenance.mkdir(parents=True)
    (maintenance / '010_source.sql').write_text(
        '\n'.join(  # noqa: S608 - тестовая SQL-фикстура
            (
                'CREATE INDEX idx_runs_created ON app.runs (created_at);',
                'CREATE INDEX idx_missing ON app.runs (created_at);',
                'DROP VIEW IF EXISTS app.run_cost;',
                'DROP INDEX IF EXISTS app.idx_runs_created;',
                'SELECT * FROM app.runs;',
                'SELECT * FROM app.ghost_table;',
                'SELECT maintenance.purge_old();',
                'SELECT maintenance.absent_fn();',
            )
        )
        + '\n',
        encoding='utf-8',
    )
    (maintenance / '060_retention_lag.sql').write_text(
        "SELECT 'runs'::TEXT AS zone\nUNION ALL SELECT 'ghost_zone'::TEXT\n",
        encoding='utf-8',
    )
    source = DirTextSource(snapshot, label='snapshot:test')
    assert source.paths() == (
        'db/maintenance/010_source.sql',
        'db/maintenance/060_retention_lag.sql',
    )

    report = check_sources(platform_root=platform, sources=[source])

    pairs = {(item.rule, item.path, item.line) for item in report.findings}
    assert ('source-only-index', 'db/maintenance/010_source.sql', 2) in pairs
    assert ('source-only-table', 'db/maintenance/010_source.sql', 6) in pairs
    assert ('source-only-function', 'db/maintenance/010_source.sql', 8) in pairs
    assert ('source-only-retention-zone', 'db/maintenance/060_retention_lag.sql', 2) in pairs
    assert not any(rule == 'source-only-table' and line in {4, 5} for rule, _path, line in pairs)
    assert report.platform_only_zones == ('sessions',)
    assert report.errors == report.findings
    assert report.as_dict()['source_labels'] == ['snapshot:test']
    stats = report.as_dict()['stats']
    assert isinstance(stats, dict)
    assert stats['platform_tables'] == 2
    assert stats['platform_views'] == 2
    assert stats['platform_indexes'] == 1
    assert stats['platform_functions'] == 1
    assert stats['platform_zones'] == 2
    assert stats['platform_files'] == 2


def test_check_sources_skips_excluded_paths(tmp_path: Path) -> None:
    platform = _platform_db(tmp_path)
    snapshot = tmp_path / 'snapshot'
    migrations = snapshot / 'db' / 'migrations'
    migrations.mkdir(parents=True)
    (migrations / '010_product.sql').write_text('SELECT * FROM app.product_only;\n', encoding='utf-8')
    (migrations / '020_platform.sql').write_text('SELECT * FROM app.runs;\n', encoding='utf-8')
    source = DirTextSource(snapshot, label='snapshot:filtered')

    excluded_paths: list[str] = []

    def exclude(path: str) -> object | None:
        if path.endswith('010_product.sql'):
            excluded_paths.append(path)
            return object()
        return None

    report = check_sources(platform_root=platform, sources=[source], is_excluded=exclude)

    assert report.findings == ()
    assert set(excluded_paths) == {'db/migrations/010_product.sql'}
    stats = report.as_dict()['stats']
    assert isinstance(stats, dict)
    assert stats['excluded_files'] == 1


def test_git_text_source_reads_commit_and_missing_ref_raises(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / 'source')
    sha = commit_files(
        repo,
        {
            'db/migrations/010.sql': 'SELECT 1;\n',
            'scripts/db/db_manager.sh': '#!/bin/sh\n',
            'src/main.py': 'x = 1\n',
        },
        'db',
    )
    source = resolve_git_source(repo, sha)

    assert isinstance(source, GitTextSource)
    assert source.label == f'{repo.name}@{sha[:12]}'
    assert source.paths() == ('db/migrations/010.sql', 'scripts/db/db_manager.sh')
    assert source.read('db/migrations/010.sql') == 'SELECT 1;\n'
    platform = _platform_db(tmp_path)
    assert check_source(source, collect_platform_schema(platform)) == []
    with pytest.raises(SyncConfigError, match='нет объекта'):
        resolve_git_source(repo, 'a' * 40)
