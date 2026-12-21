"""Правила и state синка: загрузка, паттерны, маппинг и валидация."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from devtools.sync.errors import SyncConfigError
from devtools.sync.rules import expand_braces, load_rules, match_pattern
from devtools.sync.state import load_state, parse_state_dict, save_state, state_summary, state_with_date

from tests.unit.devtools.sync_support import load_real_rules, make_state

if TYPE_CHECKING:
    from pathlib import Path

    from devtools.sync.rules import SyncRules


def _cluster_key(rules: SyncRules, path: str) -> str:
    cluster = rules.cluster_for(path)
    assert cluster is not None
    return cluster.key


def test_real_rules_cover_clusters_exclusions_and_provenance() -> None:
    rules = load_real_rules()

    assert [cluster.key for cluster in rules.clusters] == ['F', 'D', 'A', 'U', 'T', 'X', 'R']
    assert rules.default_cluster == 'R'
    assert rules.default_cluster_rule().key == 'R'
    assert set(rules.models) >= {
        'plan_reviewer',
        'worker',
        'per_worker_reviewer',
        'final_acceptor',
        'fallback_acceptor',
    }
    assert rules.forbidden_lexicon
    assert rules.exclusions
    assert rules.renames
    assert rules.adaptations
    assert rules.state_path.is_file()

    excluded_pattern = next(item for item in rules.exclusions if item.pattern.endswith('/**'))
    excluded_path = excluded_pattern.pattern[:-3] + '/sample.py'
    assert rules.excluded_for(excluded_path) == excluded_pattern
    assert rules.excluded_for('src/application/chat/sample.py') is None

    assert rules.is_allowed_provenance('CHANGELOG.md')
    assert rules.is_allowed_provenance('docs/adr/0001-engine-extraction.md')
    assert rules.is_allowed_provenance('devtools/sync/sync_rules.toml')
    assert not rules.is_allowed_provenance('src/application/chat/sample.py')


def test_cluster_mapping_handles_dot_paths_and_adaptations() -> None:
    rules = load_real_rules()

    assert _cluster_key(rules, '.github/workflows/audit.yml') == 'F'
    assert _cluster_key(rules, 'db/maintenance/060_retention_lag.sql') == 'D'
    assert _cluster_key(rules, 'devtools/sync/rules.py') == 'F'
    assert _cluster_key(rules, 'src/ui_reflex/workspace/components/chat.py') == 'U'
    assert _cluster_key(rules, 'devtools/bench/cli.py') == 'T'
    assert _cluster_key(rules, 'docs/arch/devtools_sync.md') == 'X'
    assert _cluster_key(rules, 'src/agent_core/agents/builder.py') == 'A'
    assert rules.cluster_for('src/domain/sample.py') is None
    assert rules.adaptation_notes_for('src/ui_reflex/workspace/state.py')
    assert rules.adaptation_notes_for('no/such/path.py') == ()


def test_brace_expansion_and_glob_matching() -> None:
    assert expand_braces('src/{a,b}/x.py') == ('src/a/x.py', 'src/b/x.py')
    assert expand_braces('a{b,c}d{e,f}') == ('abde', 'abdf', 'acde', 'acdf')
    assert expand_braces('src/a/x.py') == ('src/a/x.py',)
    assert expand_braces('src/{a}/x.py') == ('src/{a}/x.py',)
    assert expand_braces('src/{a,b/x.py') == ('src/{a,b/x.py',)

    assert match_pattern('src/agent_core/agents/x.py', 'src/agent_core/agents/**')
    assert match_pattern('src/agent_core/agents/deep/x.py', 'src/agent_core/agents/**')
    assert match_pattern('src/x.py', 'src/**/*.py')
    assert match_pattern('src/a/b/x.py', 'src/**/*.py')
    assert not match_pattern('other/src/x.py', 'src/**/*.py')
    assert not match_pattern('src/x.txt', 'src/**/*.py')
    assert match_pattern('docs', 'docs/**')
    assert match_pattern('src\\ui_reflex\\app.py', 'src/ui_reflex/**')
    assert match_pattern('./docs/guide.md', 'docs/**')
    assert not match_pattern('docs/guide.md', 'docs/*.toml')


def test_load_rules_custom_path_and_validation(tmp_path: Path) -> None:
    source_text = load_real_rules().raw_path.read_text(encoding='utf-8')
    rules_path = tmp_path / 'sync_rules.toml'
    rules_path.write_text(source_text, encoding='utf-8')
    custom = load_rules(tmp_path, rules_path)

    assert custom.repo_root == tmp_path.resolve()
    assert custom.raw_path == rules_path.resolve()

    rules_path.write_text(source_text.replace('schema_version = 1', 'schema_version = 2', 1), encoding='utf-8')
    with pytest.raises(SyncConfigError, match='schema_version'):
        load_rules(tmp_path, rules_path)

    rules_path.write_text(source_text.replace('[models]', '[missing_models]', 1), encoding='utf-8')
    with pytest.raises(SyncConfigError, match='models'):
        load_rules(tmp_path, rules_path)

    with pytest.raises(SyncConfigError, match='Не найден файл правил'):
        load_rules(tmp_path, tmp_path / 'absent.toml')


def test_state_round_trip_lf_and_summary(tmp_path: Path) -> None:
    real = load_real_rules()
    loaded = load_state(real.state_path)
    assert len(loaded.source_local_commit) == 40
    assert len(loaded.platform_mirror_commit) == 64

    state = make_state(
        source_common_base='a' * 40,
        source_local='b' * 40,
        source_remote='c' * 40,
        platform_previous='d' * 40,
        platform_synced='e' * 40,
        platform_mirror='f' * 64,
    )
    target = tmp_path / 'state.toml'
    save_state(target, state)
    raw = target.read_bytes()
    assert b'\r\n' not in raw
    assert raw.endswith(b'\n')
    assert load_state(target) == state

    summary = state_summary(state)
    assert 'обновлено' in summary
    assert 'a' * 12 in summary
    assert 'f' * 12 in summary
    assert parse_state_dict(state.as_dict()) == state

    updated = state_with_date(state, platform_synced_commit='1' * 40)
    assert updated.updated_at == datetime.now(UTC).date().isoformat()
    assert updated.platform_synced_commit == '1' * 40
    assert updated.platform_previous_commit == 'd' * 40


def test_state_validation_rejects_bad_values(tmp_path: Path) -> None:
    with pytest.raises(SyncConfigError, match='SHA-1'):
        save_state(tmp_path / 'bad.toml', make_state(source_local='abc'))

    invalid = tmp_path / 'invalid.toml'
    invalid.write_text(real_state_text().replace('1' * 40, 'z' * 40, 1), encoding='utf-8')
    with pytest.raises(SyncConfigError, match='SHA-1'):
        load_state(invalid)

    short_mirror = tmp_path / 'short-mirror.toml'
    short_mirror.write_text(real_state_text().replace('f' * 64, 'f' * 40, 1), encoding='utf-8')
    loaded = load_state(short_mirror)
    assert len(loaded.platform_mirror_commit) == 40

    with pytest.raises(SyncConfigError, match='Не найден state-файл'):
        load_state(tmp_path / 'absent.toml')


def real_state_text() -> str:
    entries = {
        'source_common_base_commit': '1' * 40,
        'source_local_commit': '2' * 40,
        'source_remote_commit': '3' * 40,
        'platform_previous_commit': '4' * 40,
        'platform_synced_commit': '5' * 40,
        'platform_mirror_commit': 'f' * 64,
    }
    lines = ['schema_version = 1', '', '[state]', 'updated_at = "2026-12-21"']
    lines.extend(f'{key} = "{value}"' for key, value in entries.items())
    return '\n'.join(lines) + '\n'
