"""Планировщик гейтов и запуск проверок devtools.sync."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from devtools.sync import gates

from tests.unit.devtools.sync_support import commit_files, git, init_repo, load_real_rules

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path


def _names(plan: gates.GatePlan) -> set[str]:
    return {check.name for check in plan.checks}


def test_path_tags_and_toolchain_plan() -> None:
    rules = load_real_rules()
    paths = ['.github/workflows/audit.yml', 'devtools/sync/rules.py', 'tests/contract/test_audit_workflow.py']
    tags = gates.classify_paths(paths, rules)

    assert set(tags) >= {'toolchain', 'tests'}
    plan = gates.plan_for_paths(paths, rules)
    names = _names(plan)

    assert {'domain_trace', 'semantic_noise', 'ruff_check', 'ruff_format', 'ruff_policy', 'ty'} <= names
    assert 'module_size' in names
    assert 'toolchain_contracts' in names
    assert 'devtools_tests' in names
    assert 'changed_tests' in names
    assert plan.checks[-1].name == 'full_check'
    assert plan.checks[-1].final
    assert plan.as_dict()['tags'] == list(tags)
    assert 'full_check' in plan.render()


def test_path_tags_cover_db_agent_ui_bench_docs_runtime() -> None:
    rules = load_real_rules()

    db_plan = gates.plan_for_paths(['db/migrations/999_sample.sql', 'scripts/db/restore_drill.py'], rules)
    assert 'db' in db_plan.tags
    assert {'db_catalog', 'db_syntax', 'db_unit', 'integration'} <= _names(db_plan)
    integration = next(check for check in db_plan.checks if check.name == 'integration')
    assert integration.requires == 'postgres'

    agent_plan = gates.plan_for_paths(['src/agent_core/agents/builder.py'], rules)
    assert 'agent' in agent_plan.tags
    assert 'agent_tests' in _names(agent_plan)

    ui_plan = gates.plan_for_paths(['src/ui_reflex/workspace/components/chat.py'], rules)
    assert {'ui', 'src'} <= set(ui_plan.tags)
    assert {'ui_unit', 'ui_compile', 'ui_browser_unit', 'ui_e2e', 'ui_visual_verify'} <= _names(ui_plan)
    assert any('SISYPHUS_UPDATE_VISUALS=1' in note for note in ui_plan.notes)

    bench_plan = gates.plan_for_paths(['devtools/bench/cli.py'], rules)
    assert 'bench' in bench_plan.tags
    assert 'bench_tests' in _names(bench_plan)

    docs_plan = gates.plan_for_paths(['docs/guide.md'], rules)
    assert docs_plan.tags == ('docs',)
    assert 'docs_contract' in _names(docs_plan)
    assert 'ruff_check' not in _names(docs_plan)

    runtime_plan = gates.plan_for_paths(['src/domain/sample.py'], rules)
    assert {'runtime', 'src'} <= set(runtime_plan.tags)
    assert {'runtime_tests', 'integration', 'ty', 'module_size'} <= _names(runtime_plan)
    assert 'agent_tests' not in _names(runtime_plan)

    devtools_plan = gates.plan_for_paths(['devtools/agent/doctor.py'], rules)
    assert 'agent_toolkit_gate' in _names(devtools_plan)
    assert 'devtools_tests' in _names(devtools_plan)


def test_changed_tests_skipped_when_more_than_twelve_paths() -> None:
    rules = load_real_rules()
    many = [f'tests/unit/test_sample_{index}.py' for index in range(13)]
    plan = gates.plan_for_paths(many, rules)

    assert 'changed_tests' not in _names(plan)
    single = gates.plan_for_paths(['tests/unit/test_sample_0.py'], rules)
    check = next(item for item in single.checks if item.name == 'changed_tests')
    assert 'tests/unit/test_sample_0.py' in check.argv


def test_run_plan_handles_statuses_env_and_skip_rules(tmp_path: Path) -> None:
    plan = gates.GatePlan(
        paths=('x',),
        tags=('docs',),
        checks=(
            gates.GateCheck(
                name='ok',
                argv=(
                    'python',
                    '-c',
                    "import os; raise SystemExit(0 if os.environ.get('SYNC_TEST_FLAG') == '1' else 3)",
                ),
                reason='ok',
                env=(('SYNC_TEST_FLAG', '1'),),
            ),
            gates.GateCheck(name='fail', argv=('python', '-c', 'print("boom"); raise SystemExit(4)'), reason='fail'),
            gates.GateCheck(name='needs_db', argv=('python', '-c', 'pass'), reason='db', requires='postgres'),
            gates.GateCheck(name='final', argv=('python', '-c', 'pass'), reason='final', final=True),
        ),
    )
    results = gates.run_plan(plan, cwd=tmp_path)
    by_name = {item.name: item for item in results}

    assert by_name['ok'].status == 'ok'
    assert by_name['ok'].returncode == 0
    assert by_name['fail'].status == 'failed'
    assert by_name['fail'].returncode == 4
    assert 'boom' in by_name['fail'].output_tail
    assert by_name['needs_db'].status == 'skipped'
    assert 'postgres' in by_name['needs_db'].skipped_reason
    assert by_name['final'].status == 'skipped'

    executed = gates.run_plan(plan, include_final=True, allow_requires=True, cwd=tmp_path)
    statuses = {item.name: item.status for item in executed}
    assert statuses['needs_db'] == 'ok'
    assert statuses['final'] == 'ok'
    assert gates._command_for_check(plan.checks[0])[0] == sys.executable


def test_plan_for_paths_normalizes_and_dedups_checks() -> None:
    rules = load_real_rules()
    plan = gates.plan_for_paths(['src\\ui_reflex\\x.py', './src/ui_reflex/x.py', ''], rules)
    names: Sequence[str] = [check.name for check in plan.checks]

    assert plan.paths == ('./src/ui_reflex/x.py', 'src/ui_reflex/x.py')
    assert len(names) == len(set(names))
    assert 'src' in plan.tags


def test_collect_changed_paths_includes_untracked(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / 'repo')
    base = commit_files(repo, {'src/app.py': 'x = 1\n'}, 'base')
    (repo / 'src' / 'app.py').write_text('x = 2\n', encoding='utf-8')
    (repo / 'untracked.txt').write_text('new\n', encoding='utf-8')

    changed = gates.collect_changed_paths(repo, base)

    assert changed == ('src/app.py', 'untracked.txt')
    assert git(repo, 'rev-parse', 'HEAD').strip() == base
