"""Контракт CI-workflow: состав job'ов и место unit/contract-прогона.

`gate` обязан исполнять unit/contract вместе со статикой, а не оставлять их
только в `coverage`; при этом контуры покрытия, БД, браузера, схемы и аудита
не должны исчезать из workflow. Платформенные отличия (SHA-256 clone,
`domain_trace`, `devtools/sync` в ty) сохраняются вместе с source-улучшениями:
кэш uv, тайминги/JUnit, изолированная E2E-БД и диагностические артефакты.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

import yaml

_WORKFLOW = Path(__file__).resolve().parents[2] / '.github' / 'workflows' / 'audit.yml'
_REQUIRED_JOBS = frozenset(
    {
        'gate',
        'coverage',
        'db-gate',
        'coverage-db',
        'restore-drill',
        'browser-acceptance',
        'audit',
        'schema',
        'devtools-agent',
        'ty',
    }
)
_TY_SCOPE = r'\bty\s+check\s+src\s+tests\s+scripts\s+devtools/audit\s+devtools/sync\b'


def _workflow() -> dict[str, Any]:
    """Разобрать YAML workflow без обхода комментариев вне YAML."""
    data: dict[str, Any] = yaml.safe_load(_WORKFLOW.read_text(encoding='utf-8'))
    assert isinstance(data, dict)
    return data


def _run_commands(job: dict[str, Any]) -> list[str]:
    """Тексты всех `run:`-шагов job'а."""
    steps = job.get('steps') or []
    return [str(step['run']) for step in steps if isinstance(step, dict) and isinstance(step.get('run'), str)]


def test_required_ci_jobs_are_preserved() -> None:
    """Ни один обязательный контур CI не удалён при правке gate."""
    jobs = _workflow()['jobs']

    assert set(jobs) >= _REQUIRED_JOBS


def test_gate_runs_unit_and_contract_tests() -> None:
    """`gate` исполняет unit/contract, как заявлено в AGENTS.md."""
    commands = _run_commands(_workflow()['jobs']['gate'])
    pattern = re.compile(r'\bpytest\s+tests/unit\s+tests/contract\b')

    assert any(pattern.search(command) for command in commands), commands


def test_gate_typecheck_uses_ty_and_not_mypy() -> None:
    """Обязательный `gate` проверяет типы через ty в полном охвате."""
    commands = '\n'.join(_run_commands(_workflow()['jobs']['gate']))
    pattern = re.compile(_TY_SCOPE)

    assert pattern.search(commands), commands
    assert 'mypy' not in commands


def test_gate_runs_domain_trace_quality_scan() -> None:
    """`gate` сканирует предметную лексику, исключённые пути и мёртвые UI-токены."""
    commands = _run_commands(_workflow()['jobs']['gate'])
    pattern = re.compile(r'\bpython\s+scripts/quality/domain_trace\.py\s+--check\b')

    assert any(pattern.search(command) for command in commands), commands


def test_ty_job_is_blocking_and_covers_full_scope() -> None:
    """Отдельный job `ty` обязателен и проверяет тот же полный охват."""
    job = _workflow()['jobs']['ty']
    commands = '\n'.join(_run_commands(job))
    pattern = re.compile(_TY_SCOPE)

    assert not job.get('continue-on-error', False)
    assert pattern.search(commands), commands


def test_coverage_job_keeps_branch_gate() -> None:
    """Coverage-контур сохраняет unit/contract и порог 75."""
    commands = _run_commands(_workflow()['jobs']['coverage'])
    combined = '\n'.join(commands)
    pattern = re.compile(r'\bpytest\s+tests/unit\s+tests/contract\b')

    assert any(pattern.search(command) for command in commands)
    assert '--cov-fail-under=75' in combined
    assert '--durations=50' in combined


def test_coverage_job_runs_package_floors_after_pytest() -> None:
    """Coverage job проверяет package floors по coverage.json после pytest."""
    commands = _run_commands(_workflow()['jobs']['coverage'])
    pytest_pattern = re.compile(r'\bpytest\s+tests/unit\s+tests/contract\b')
    floors_pattern = re.compile(r'\bpython\s+scripts/quality/coverage_floors\.py\s+coverage\.json\b')
    pytest_index = next(index for index, command in enumerate(commands) if pytest_pattern.search(command))
    floors_index = next(index for index, command in enumerate(commands) if floors_pattern.search(command))

    assert '--cov-report=json:coverage.json' in commands[pytest_index]
    assert floors_index > pytest_index


def test_coverage_db_job_runs_make_coverage_db() -> None:
    """Job coverage-db получает package floors через make coverage-db."""
    commands = _run_commands(_workflow()['jobs']['coverage-db'])
    pattern = re.compile(r'\bmake\s+coverage-db\b')

    assert any(pattern.search(command) for command in commands), commands


def test_db_browser_and_audit_gates_keep_their_commands() -> None:
    """БД-gate, браузерная приёмка и аудит остаются на своих командах."""
    jobs = _workflow()['jobs']

    db_commands = '\n'.join(_run_commands(jobs['db-gate']))
    browser_commands = '\n'.join(_run_commands(jobs['browser-acceptance']))
    audit_commands = '\n'.join(_run_commands(jobs['audit']))

    assert 'pytest tests/integration' in db_commands
    assert '--require-db' in db_commands
    assert 'pytest tests/e2e' in browser_commands
    assert '--require-ui' in browser_commands
    assert 'make audit' in audit_commands


def test_browser_acceptance_excludes_visual_baselines_and_keeps_junit() -> None:
    """Linux-прогон исключает visual baseline и сохраняет тайминги/JUnit."""
    commands = _run_commands(_workflow()['jobs']['browser-acceptance'])
    browser = next((command for command in commands if 'pytest tests/e2e' in command), None)

    assert browser is not None, commands
    tokens = shlex.split(browser)
    assert '--require-ui' in tokens
    assert '--durations=50' in tokens
    assert '-m' in tokens
    assert tokens[tokens.index('-m') + 1] == 'not visual'
    assert '--junitxml=browser-acceptance-junit.xml' in tokens


def test_setup_uv_steps_enable_cache() -> None:
    """Шаги setup-uv явно включают кеш, не полагаясь на дефолт действия."""
    jobs = _workflow()['jobs']
    steps = [step for job in jobs.values() for step in (job.get('steps') or []) if isinstance(step, dict)]
    uv_steps = [step for step in steps if step.get('uses') == 'astral-sh/setup-uv@v5']

    assert uv_steps
    for step in uv_steps:
        assert (step.get('with') or {}).get('enable-cache') is True, step


def test_browser_acceptance_uploads_diagnostics_always() -> None:
    """Browser-acceptance загружает `.ui_tests/` и логи даже при падении."""
    job = _workflow()['jobs']['browser-acceptance']
    steps = job.get('steps') or []
    uploads = [step for step in steps if isinstance(step, dict) and step.get('uses') == 'actions/upload-artifact@v4']

    assert uploads, 'browser-acceptance должен загружать артефакты'
    matched = [
        step
        for step in uploads
        if '.ui_tests/' in str(step.get('with', {}).get('path', ''))
        and 'logs/' in str(step.get('with', {}).get('path', ''))
    ]
    assert matched, uploads
    assert all(step.get('if') == 'always()' for step in matched)
    assert matched[0]['with'].get('if-no-files-found') == 'ignore'
    assert 'browser-acceptance-junit.xml' in str(matched[0]['with'].get('path', ''))


def test_browser_acceptance_uses_isolated_e2e_database() -> None:
    """Browser-acceptance создаёт, релизит и удаляет отдельную БД, не dev."""
    job = _workflow()['jobs']['browser-acceptance']
    env = job.get('env') or {}
    e2e_dsn = str(env.get('SISYPHUS_E2E_DATABASE_URL', ''))

    assert e2e_dsn.endswith('/sisyphus_e2e')
    assert '/sisyphus_dev' not in e2e_dsn
    assert 'DATABASE_URL' not in env, 'dev DSN не должен передаваться job-wide'

    steps = [step for step in (job.get('steps') or []) if isinstance(step, dict)]
    commands = [str(step.get('run', '')) for step in steps]
    create_index = next(index for index, command in enumerate(commands) if 'CREATE DATABASE sisyphus_e2e' in command)
    release_index = next(index for index, command in enumerate(commands) if 'scripts/db/db_release.py' in command)
    build_index = next(index for index, command in enumerate(commands) if 'src.ui_reflex.run --build-only' in command)
    browser_index = next(index for index, command in enumerate(commands) if 'pytest tests/e2e' in command)
    drop_index = next(
        index
        for index, command in enumerate(commands)
        if 'DROP DATABASE IF EXISTS sisyphus_e2e WITH (FORCE)' in command
    )

    assert create_index < release_index < build_index < browser_index < drop_index
    release_env = steps[release_index].get('env') or {}
    assert release_env.get('DATABASE_URL') == '${{ env.SISYPHUS_E2E_DATABASE_URL }}'
    assert release_env.get('PERSISTENCE_DSN') == '${{ env.SISYPHUS_E2E_DATABASE_URL }}'
    assert '--require-ui' in commands[browser_index]
    drop_step = steps[drop_index]
    assert 'pg_terminate_backend' in commands[drop_index]
    assert drop_step.get('if') == 'always()'
