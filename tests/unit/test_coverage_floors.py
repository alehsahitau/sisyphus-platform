"""Тесты скрипта минимального покрытия критических пакетов."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from scripts.quality import coverage_floors

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def _files_for_all_packages(percent: float = 100.0) -> dict[str, dict[str, object]]:
    """Синтетический coverage.json: каждый критический пакет в одном файле."""
    files: dict[str, dict[str, object]] = {}
    covered = int(percent)
    for package in coverage_floors.CRITICAL_FLOORS:
        files[f'{package}/probe.py'] = {
            'summary': {
                'covered_lines': covered,
                'num_statements': 100,
                'covered_branches': 0,
                'num_branches': 0,
            }
        }
    return files


def test_package_percent_combines_lines_and_branches() -> None:
    """Процент пакета складывает строки и ветви всех его файлов."""
    files = {
        'src/application/runs/a.py': {
            'summary': {
                'covered_lines': 8,
                'num_statements': 10,
                'covered_branches': 1,
                'num_branches': 2,
            }
        },
        'src/application/runs/b.py': {
            'summary': {
                'covered_lines': 2,
                'num_statements': 2,
                'covered_branches': 0,
                'num_branches': 0,
            }
        },
        'src/other/a.py': {
            'summary': {'covered_lines': 99, 'num_statements': 100},
        },
    }

    assert coverage_floors.package_percent(files, 'src/application/runs') == 11 / 14 * 100
    assert coverage_floors.package_percent(files, 'src/missing') is None


def test_package_percent_accepts_windows_paths() -> None:
    """Пути coverage.json с обратными слэшами (Windows) относятся к пакету."""
    files = {
        r'src\application\runs\a.py': {
            'summary': {
                'covered_lines': 9,
                'num_statements': 10,
                'covered_branches': 0,
                'num_branches': 0,
            }
        }
    }

    assert coverage_floors.package_percent(files, 'src/application/runs') == 90.0


def test_check_floors_reports_below_and_missing() -> None:
    """Пакет ниже порога и отсутствующий пакет не проходят проверку."""
    files = _files_for_all_packages()
    files['src/domain/probe.py'] = {
        'summary': {'covered_lines': 10, 'num_statements': 100, 'num_branches': 0, 'covered_branches': 0}
    }
    del files['src/infrastructure/masking/probe.py']

    results = {result.package: result for result in coverage_floors.check_floors(files)}

    assert results['src/application/runs'].ok is True
    assert results['src/domain'].ok is False
    assert results['src/domain'].percent == 10.0
    assert results['src/infrastructure/masking'].ok is False
    assert results['src/infrastructure/masking'].percent is None


def test_main_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Exit 0 при выполнении всех порогов, 1 при провале, 2 без отчёта."""
    good = tmp_path / 'good.json'
    good.write_text(json.dumps({'files': _files_for_all_packages()}), encoding='utf-8')
    bad = tmp_path / 'bad.json'
    bad_files = _files_for_all_packages()
    bad_files['src/ui_reflex/projection/probe.py'] = {
        'summary': {'covered_lines': 0, 'num_statements': 10, 'num_branches': 0, 'covered_branches': 0}
    }
    bad.write_text(json.dumps({'files': bad_files}), encoding='utf-8')

    assert coverage_floors.main([str(good)]) == 0
    assert coverage_floors.main([str(bad)]) == 1
    assert coverage_floors.main([str(tmp_path / 'absent.json')]) == 2
    assert 'ниже порога' in capsys.readouterr().out


def test_main_rejects_malformed_or_flat_report(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Битый JSON и отчёт без раздела files дают exit 2."""
    broken = tmp_path / 'broken.json'
    broken.write_text('{', encoding='utf-8')
    flat = tmp_path / 'flat.json'
    flat.write_text(json.dumps({'meta': {}}), encoding='utf-8')

    assert coverage_floors.main([str(broken)]) == 2
    assert coverage_floors.main([str(flat)]) == 2
    assert 'нет раздела `files`' in capsys.readouterr().err
