"""Общие helper'ы CLI-скриптов: bootstrap, quality-примитивы и parity матрицы слоёв."""

from __future__ import annotations

from pathlib import Path

import scripts._bootstrap as bootstrap
import scripts.quality._common as common
import scripts.quality.project_structure as structure
import scripts.quality.ruff_policy as policy
import scripts.quality.semantic_noise as noise

from tests.contract.test_clean_architecture_contracts import _LAYER_MATRIX


def test_bootstrap_root_is_validated_repository_root() -> None:
    """Bootstrap находит корень по `pyproject.toml`, а не по глубине вызова."""
    assert Path(__file__).resolve().parents[2] == bootstrap.REPO_ROOT
    assert (bootstrap.REPO_ROOT / 'pyproject.toml').is_file()
    assert policy.REPO_ROOT == bootstrap.REPO_ROOT
    assert noise.REPO_ROOT == bootstrap.REPO_ROOT


def test_common_finding_has_single_shape_for_scanners() -> None:
    """Общая находка совместима и с политикой подавлений, и с шумом, и с ошибками."""
    minimal = common.Finding(Path('sample.py'), 3, 'PLC0415', 'detail')
    severity = common.Finding(
        path=Path('sample.sh'),
        line=5,
        rule='N2',
        detail='detail',
        error=True,
    )

    assert minimal.error is False
    assert severity.error is True
    assert (minimal.path, minimal.line, minimal.rule, minimal.detail) == (Path('sample.py'), 3, 'PLC0415', 'detail')


def test_scanner_exclusions_share_common_dirs_without_losing_own_boundaries() -> None:
    """Общий набор каталогов не сужает и не расширяет границы конкретного сканера."""
    assert policy.EXCLUDED_DIRS >= common.COMMON_EXCLUDED_DIRS
    assert noise.EXCLUDED_DIRS >= common.COMMON_EXCLUDED_DIRS
    assert structure.EXCLUDED_DIRS >= common.COMMON_EXCLUDED_DIRS
    assert '.bench' in noise.EXCLUDED_DIRS
    assert '.ty_cache' not in noise.EXCLUDED_DIRS
    assert 'db' in policy.EXCLUDED_DIRS
    assert '.pytest_cache' in structure.EXCLUDED_DIRS


def test_excluded_project_helper_matches_only_agent_toolkit(tmp_path: Path) -> None:
    """Отдельный проект `devtools/agent` исключается, остальные пути — нет."""
    assert common.is_excluded_project(bootstrap.REPO_ROOT / 'devtools' / 'agent' / 'src' / 'x.py') is True
    assert common.is_excluded_project(bootstrap.REPO_ROOT / 'devtools' / 'audit' / 'x.py') is False
    assert common.is_excluded_project(tmp_path / 'other' / 'x.py') is False


def test_layer_matrix_is_single_script_source_and_matches_contract() -> None:
    """Матрица карты импортируется из общего модуля и совпадает с контрактной."""
    assert structure.LAYER_MATRIX is common.LAYER_MATRIX
    assert common.LAYER_MATRIX == _LAYER_MATRIX
