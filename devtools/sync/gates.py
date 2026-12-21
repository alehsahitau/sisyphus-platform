"""Планировщик затронутых гейтов синка по изменённым путям."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

from devtools.sync.gitutil import diff_name_only, working_tree_state

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from devtools.sync.rules import SyncRules

__all__ = [
    'GateCheck',
    'GatePlan',
    'GateRunResult',
    'classify_paths',
    'collect_changed_paths',
    'plan_for_paths',
    'run_plan',
]

_CLUSTER_TO_TAG = {
    'F': 'toolchain',
    'D': 'db',
    'A': 'agent',
    'U': 'ui',
    'T': 'bench',
    'X': 'docs',
    'R': 'runtime',
}

_TY_SCOPE = ('src', 'tests', 'scripts', 'devtools/audit', 'devtools/sync')
_MAX_CHANGED_TESTS = 12
_MIN_UV_PYTHON_ARGS = 3
_MIN_UV_RUN_ARGS = 2


@dataclass(frozen=True, slots=True)
class GateCheck:
    """Одна рекомендуемая проверка."""

    name: str
    argv: tuple[str, ...]
    reason: str
    requires: str = ''
    env: tuple[tuple[str, str], ...] = ()
    final: bool = False

    @property
    def command(self) -> str:
        """Строка команды для отображения и документации."""
        prefix = ' '.join(f'{key}={value}' for key, value in self.env)
        body = ' '.join(shlex.quote(item) for item in self.argv)
        return f'{prefix} {body}'.strip()

    def as_dict(self) -> dict[str, object]:
        """JSON-представление проверки."""
        return {
            'name': self.name,
            'command': self.command,
            'reason': self.reason,
            'requires': self.requires,
            'final': self.final,
        }


@dataclass(frozen=True, slots=True)
class GatePlan:
    """План проверок по изменённым путям."""

    paths: tuple[str, ...]
    tags: tuple[str, ...]
    checks: tuple[GateCheck, ...]
    notes: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        """JSON-представление плана."""
        return {
            'paths': list(self.paths),
            'tags': list(self.tags),
            'checks': [check.as_dict() for check in self.checks],
            'notes': list(self.notes),
        }

    def render(self) -> str:
        """Человекочитаемый markdown-план."""
        lines = [
            f'Пути: {len(self.paths)}; теги: {", ".join(self.tags) or "нет"}',
            '',
            '| Проверка | Команда | Зачем | Требует |',
            '|---|---|---|---|',
        ]
        for check in self.checks:
            marker = ' (final)' if check.final else ''
            lines.append(f'| `{check.name}`{marker} | `{check.command}` | {check.reason} | {check.requires or "—"} |')
        if self.notes:
            lines.extend(('', 'Заметки:', *[f'- {note}' for note in self.notes]))
        return '\n'.join(lines)


@dataclass(frozen=True, slots=True)
class GateRunResult:
    """Итог выполнения одной проверки."""

    name: str
    status: str
    returncode: int | None = None
    output_tail: str = ''
    skipped_reason: str = ''

    def as_dict(self) -> dict[str, object]:
        """JSON-представление результата."""
        return {
            'name': self.name,
            'status': self.status,
            'returncode': self.returncode,
            'output_tail': self.output_tail,
            'skipped_reason': self.skipped_reason,
        }


def _tags_for_path(path: str, rules: SyncRules) -> set[str]:
    tags: set[str] = set()
    cluster = rules.cluster_for(path)
    key = cluster.key if cluster is not None else rules.default_cluster
    tag = _CLUSTER_TO_TAG.get(key, 'runtime')
    tags.add(tag)
    if path.startswith('tests/'):
        tags.add('tests')
    if path.startswith('docs/') or path in {'AGENTS.md', 'README.md', 'CHANGELOG.md', 'THIRD_PARTY_NOTICES.md'}:
        tags.add('docs')
    if path.startswith('src/'):
        tags.add('src')
    return tags


def classify_paths(paths: Sequence[str], rules: SyncRules) -> tuple[str, ...]:
    """Вернуть отсортированные теги для набора путей."""
    tags: set[str] = set()
    for path in paths:
        tags.update(_tags_for_path(path, rules))
    return tuple(sorted(tags))


def plan_for_paths(  # noqa: C901, PLR0912, PLR0915 - линейная сборка плана по тегам
    paths: Sequence[str], rules: SyncRules, *, base_label: str = ''
) -> GatePlan:
    """Построить план проверок для изменённых путей."""
    normalized = tuple(sorted({path.replace('\\', '/') for path in paths if path}))
    tags = classify_paths(normalized, rules)
    tag_set = set(tags)
    checks: list[GateCheck] = []
    notes: list[str] = []
    py_changed = any(path.endswith('.py') for path in normalized)

    def add(
        name: str,
        argv: Sequence[str],
        reason: str,
        *,
        requires: str = '',
        env: Sequence[tuple[str, str]] = (),
        final: bool = False,
    ) -> None:
        checks.append(
            GateCheck(
                name=name,
                argv=tuple(argv),
                reason=reason,
                requires=requires,
                env=tuple(env),
                final=final,
            )
        )

    add(
        'domain_trace',
        ('uv', 'run', 'python', 'scripts/quality/domain_trace.py', '--check'),
        'удалённая предметная лексика и мёртвые UI-токены',
    )
    add(
        'semantic_noise',
        ('uv', 'run', 'python', 'scripts/quality/semantic_noise.py'),
        'семантический шум комментариев/доков',
    )
    if py_changed or 'toolchain' in tag_set:
        add('ruff_check', ('uv', 'run', 'ruff', 'check', '.'), 'lint изменённого Python-контура')
        add('ruff_format', ('uv', 'run', 'ruff', 'format', '--check', '.'), 'форматирование Python')
        add(
            'ruff_policy', ('uv', 'run', 'python', 'scripts/quality/ruff_policy.py'), 'политика подавлений PLC0415/S608'
        )
    if py_changed or 'toolchain' in tag_set or 'src' in tag_set:
        add('ty', ('uv', 'run', 'ty', 'check', *_TY_SCOPE), 'strict type-check полного охвата')
    if 'src' in tag_set or 'toolchain' in tag_set:
        add(
            'module_size',
            ('uv', 'run', 'python', 'scripts/quality/module_size.py', '--check'),
            'политика размера модулей src',
        )

    test_paths = tuple(
        path
        for path in normalized
        if path.startswith('tests/')
        and path.endswith('.py')
        and not path.startswith(('tests/e2e/', 'tests/unit/ui_reflex/'))
    )
    if test_paths and len(test_paths) <= _MAX_CHANGED_TESTS:
        add(
            'changed_tests',
            ('uv', 'run', 'pytest', *test_paths, '-q', '-p', 'no:cacheprovider'),
            'изменённые unit/contract-тесты',
        )

    if 'docs' in tag_set and tag_set <= {'docs', 'tests'}:
        add(
            'docs_contract',
            ('uv', 'run', 'pytest', 'tests/contract', '-q', '-m', 'not browser'),
            'контракты документов/конфигов',
        )
    if 'toolchain' in tag_set:
        add(
            'toolchain_contracts',
            (
                'uv',
                'run',
                'pytest',
                'tests/contract/test_audit_workflow.py',
                'tests/contract/test_module_size.py',
                'tests/contract/test_config_files.py',
                'tests/unit/test_module_size.py',
                'tests/unit/test_scripts_bootstrap_common.py',
                '-q',
            ),
            'контракты toolchain/quality/CI',
        )
    if any(
        path.startswith(('devtools/agent/', 'devtools/audit/', 'devtools/sync/', 'scripts/quality/'))
        for path in normalized
    ):
        add(
            'devtools_tests',
            ('uv', 'run', 'pytest', 'tests/unit/devtools', 'tests/unit/test_scripts_bootstrap_common.py', '-q'),
            'тесты devtools и quality-скриптов',
        )
    if any(path.startswith('devtools/agent/') for path in normalized):
        add('agent_toolkit_gate', ('make', 'agent-toolkit-check'), 'ruff/ty/pytest devtools/agent')

    if 'db' in tag_set:
        add('db_catalog', ('uv', 'run', 'python', 'scripts/db/db_catalog.py', '--check'), 'каталог БД, SQL и docs')
        add('db_syntax', ('uv', 'run', 'python', 'scripts/db/sql_syntax.py'), 'sqlglot-синтаксис SQL')
        add(
            'db_unit',
            (
                'uv',
                'run',
                'pytest',
                'tests/unit/infrastructure/test_db_inventory.py',
                'tests/unit/infrastructure/test_sql_syntax.py',
                'tests/unit/test_db_release.py',
                'tests/contract/test_db_catalog.py',
                '-q',
            ),
            'unit/contract инвентаря БД',
        )
        add(
            'integration',
            ('uv', 'run', 'pytest', 'tests/integration', '-q', '--require-db'),
            'DB-интеграция (skip = fail)',
            requires='postgres',
        )
    if 'agent' in tag_set:
        add(
            'agent_tests',
            (
                'uv',
                'run',
                'pytest',
                'tests/unit/agent_core',
                'tests/unit/bootstrap',
                'tests/contract/test_agent_capabilities_contract.py',
                'tests/contract/test_product_skills.py',
                '-q',
                '-m',
                'not browser',
            ),
            'agent_core/MCP/registry/tools',
        )
    if 'runtime' in tag_set:
        add(
            'runtime_tests',
            (
                'uv',
                'run',
                'pytest',
                'tests/unit/application',
                'tests/unit/infrastructure',
                'tests/unit/domain',
                'tests/unit/tasks',
                'tests/contract',
                '-q',
                '-m',
                'not browser',
            ),
            'application/infrastructure/contracts',
        )
        add(
            'integration',
            ('uv', 'run', 'pytest', 'tests/integration', '-q', '--require-db'),
            'DB-интеграция (skip = fail)',
            requires='postgres',
        )
    if 'bench' in tag_set:
        add(
            'bench_tests',
            (
                'uv',
                'run',
                'pytest',
                'tests/unit/devtools/test_bench.py',
                'tests/unit/devtools/test_cli_shims.py',
                'tests/unit/devtools/test_gaia2_tau2_adapters.py',
                '-q',
            ),
            'devtools/bench',
        )
    if 'ui' in tag_set:
        add(
            'ui_unit',
            (
                'uv',
                'run',
                'pytest',
                'tests/unit/ui_reflex',
                'tests/unit/infrastructure/test_ui_config.py',
                'tests/unit/infrastructure/test_ui_palette_contrast.py',
                '-q',
            ),
            'UI unit/contract',
        )
        add('ui_compile', ('make', 'reflex-compile'), 'сборка Reflex UI')
        add(
            'ui_browser_unit',
            ('uv', 'run', 'pytest', 'tests/unit', '-m', 'browser', '--require-ui', '-q'),
            'Chromium browser-unit',
            requires='postgres+browser',
        )
        add(
            'ui_e2e',
            ('uv', 'run', 'pytest', 'tests/e2e', '--require-ui', '-q', '-p', 'no:cacheprovider'),
            'E2E-приёмка UI',
            requires='postgres+browser',
        )
        add(
            'ui_visual_verify',
            ('uv', 'run', 'pytest', 'tests/e2e/test_reflex_worker_acceptance.py', '-q', '--require-ui', '-m', 'visual'),
            'проверка визуальных эталонов',
            requires='postgres+browser',
        )
        notes.append(
            'Если UI/эталоны изменились — сначала переснять: '
            '`SISYPHUS_UPDATE_VISUALS=1 uv run pytest tests/e2e/test_reflex_worker_acceptance.py -q --require-ui -m visual`, '
            'затем `ui_visual_verify` без флага.'
        )

    deduped: list[GateCheck] = []
    seen: set[str] = set()
    for check in checks:
        if check.name not in seen:
            seen.add(check.name)
            deduped.append(check)
    deduped.append(
        GateCheck(
            name='full_check',
            argv=('make', 'check'),
            reason='Финальный полный гейт (ruff/format/ty/policy/unit+contract/coverage)',
            final=True,
        )
    )
    if base_label:
        notes.append(f'База diff: `{base_label}`')
    return GatePlan(paths=normalized, tags=tags, checks=tuple(deduped), notes=tuple(notes))


def _resolve_binary(name: str) -> str:
    if name == 'uv':
        found = shutil.which('uv') or shutil.which('uv.exe')
        return found or name
    if name == 'make':
        found = shutil.which('make') or shutil.which('make.exe')
        return found or name
    if name == 'python':
        return sys.executable
    return name


def _command_for_check(check: GateCheck) -> list[str]:
    argv = list(check.argv)
    if argv and argv[0] == 'uv' and len(argv) >= _MIN_UV_PYTHON_ARGS and argv[1] == 'run' and argv[2] == 'python':
        argv = [sys.executable, *argv[3:]]
    elif argv and argv[0] == 'uv' and len(argv) >= _MIN_UV_RUN_ARGS and argv[1] == 'run':
        uv_bin = _resolve_binary('uv')
        argv = [uv_bin, 'run', *argv[2:]]
    else:
        argv = [_resolve_binary(argv[0]), *argv[1:]] if argv else argv
    return argv


def run_plan(
    plan: GatePlan,
    *,
    include_final: bool = False,
    allow_requires: bool = False,
    cwd: Path | None = None,
) -> list[GateRunResult]:
    """Выполнить проверки плана (без final и requires по умолчанию)."""
    results: list[GateRunResult] = []
    for check in plan.checks:
        if check.final and not include_final:
            results.append(
                GateRunResult(name=check.name, status='skipped', skipped_reason='final-гейт отключён (--include-final)')
            )
            continue
        if check.requires and not allow_requires:
            results.append(
                GateRunResult(
                    name=check.name, status='skipped', skipped_reason=f'требует {check.requires} (--run-requires)'
                )
            )
            continue
        env = None
        if check.env:
            env = os.environ.copy()
            env.update(dict(check.env))
        argv = _command_for_check(check)
        try:
            completed = subprocess.run(  # noqa: S603 - argv из фиксированного плана проверок
                argv,
                cwd=cwd,
                env=env,
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                check=False,
            )
        except OSError as exc:
            results.append(GateRunResult(name=check.name, status='error', returncode=None, skipped_reason=str(exc)))
            continue
        tail = '\n'.join((completed.stdout + completed.stderr).splitlines()[-20:])
        status = 'ok' if completed.returncode == 0 else 'failed'
        results.append(GateRunResult(name=check.name, status=status, returncode=completed.returncode, output_tail=tail))
    return results


def collect_changed_paths(repo: Path, base: str) -> tuple[str, ...]:
    """Изменённые пути между base и текущим рабочим деревом (включая untracked)."""
    changed = set(diff_name_only(repo, base))
    state = working_tree_state(repo)
    changed.update(state.untracked)
    return tuple(sorted(changed))
