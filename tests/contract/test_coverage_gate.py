"""Контракт Makefile: coverage-цели запускают per-package floors."""

from __future__ import annotations

import re
from pathlib import Path

_MAKEFILE = Path(__file__).resolve().parents[2] / 'Makefile'
_PYTEST = re.compile(r'\bpytest\b')
_FLOORS = re.compile(r'\bpython\s+scripts/quality/coverage_floors\.py\s+coverage\.json\b')


def _recipe(target: str) -> list[str]:
    """Строки рецепта Make-цели без ведущих табов."""
    recipe: list[str] = []
    in_target = False
    for line in _MAKEFILE.read_text(encoding='utf-8').splitlines():
        if not in_target:
            if re.match(rf'^{re.escape(target)}:', line):
                in_target = True
            continue
        if line.startswith('\t'):
            recipe.append(line.strip())
        elif line.strip():
            break
    assert recipe, f'цель {target} не найдена'
    return recipe


def test_coverage_target_generates_json_and_checks_floors() -> None:
    """`make coverage` сохраняет json-отчёт и порог 75, затем проверяет floors."""
    recipe = _recipe('coverage')
    pytest_index = next(index for index, line in enumerate(recipe) if _PYTEST.search(line))
    floors_index = next(index for index, line in enumerate(recipe) if _FLOORS.search(line))
    pytest_line = recipe[pytest_index]

    assert floors_index > pytest_index
    assert '--cov-report=json:coverage.json' in pytest_line
    assert '--cov-report=term:skip-covered' in pytest_line
    assert '--cov-fail-under=75' in pytest_line


def test_coverage_db_target_checks_floors_after_pytest() -> None:
    """`make coverage-db` проверяет floors по branch-отчёту coverage.json."""
    recipe = _recipe('coverage-db')
    pytest_index = next(index for index, line in enumerate(recipe) if _PYTEST.search(line))
    floors_index = next(index for index, line in enumerate(recipe) if _FLOORS.search(line))
    pytest_line = recipe[pytest_index]

    assert floors_index > pytest_index
    assert '--cov-branch' in pytest_line
    assert '--cov-report=json:coverage.json' in pytest_line
    assert '--cov-fail-under=75' in pytest_line


def test_check_target_runs_coverage_floors() -> None:
    """`make check` включает coverage, а значит и package floors."""
    recipe = _recipe('check')
    pattern = re.compile(r'(\$\(MAKE\)|\bmake)\s+coverage\b')

    assert any(pattern.search(line) for line in recipe), recipe
