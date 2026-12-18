"""Проверка минимального покрытия критических пакетов по `coverage.json`.

Глобальный порог 75% не мешает одному пакету провалиться ниже гейта за счёт
высокого покрытия остальных. Скрипт проверяет нижние границы для критических
пакетов (runs, approvals, domain, http, masking, projection) по машинному
отчёту coverage.py (`--cov-report=json:coverage.json`) и возвращает exit 1 при
нарушении. Вызывается после pytest из `make coverage`, `make coverage-db` и
CI-шага `coverage`.

Запуск:
    uv run python scripts/quality/coverage_floors.py coverage.json
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

#: Порог 75 (строки + ветви): пакет не должен проваливаться ниже гейта за счёт
#: остального кода; повышение — осознанное решение по каждому пакету.
CRITICAL_FLOORS: dict[str, float] = {
    'src/application/runs': 75.0,
    'src/application/approvals': 75.0,
    'src/domain': 75.0,
    'src/infrastructure/http': 75.0,
    'src/infrastructure/masking': 75.0,
    'src/ui_reflex/projection': 75.0,
}


@dataclass(frozen=True, slots=True)
class FloorResult:
    """Покрытие пакета и его порог."""

    package: str
    percent: float | None
    floor: float

    @property
    def ok(self) -> bool:
        """Пакет найден в отчёте и его покрытие не ниже порога."""
        return self.percent is not None and self.percent >= self.floor


def _normalized_path(path: str) -> str:
    """Привести путь отчёта к POSIX-виду для сравнения префиксов."""
    return path.replace('\\', '/')


def _covered_and_total(summary: Mapping[str, Any]) -> tuple[int, int]:
    """Сложить покрытые/всего по строкам и ветвям из summary файла."""
    covered = int(summary.get('covered_lines', 0))
    total = int(summary.get('num_statements', 0))
    branches = int(summary.get('num_branches', 0))
    if branches:
        covered += int(summary.get('covered_branches', 0))
        total += branches
    return covered, total


def package_percent(files: Mapping[str, Any], package: str) -> float | None:
    """Процент покрытия пакета по файлам отчёта; `None`, если файлов нет."""
    prefix = f'{package.rstrip("/")}/'
    covered = 0
    total = 0
    matched = False
    for raw_path, entry in files.items():
        path = _normalized_path(str(raw_path))
        if path != package.rstrip('/') and not path.startswith(prefix):
            continue
        matched = True
        if not isinstance(entry, Mapping):
            continue
        summary = entry.get('summary')
        if not isinstance(summary, Mapping):
            continue
        file_covered, file_total = _covered_and_total(summary)
        covered += file_covered
        total += file_total
    if not matched or total == 0:
        return None
    return covered / total * 100


def check_floors(
    files: Mapping[str, Any],
    floors: Mapping[str, float] | None = None,
) -> list[FloorResult]:
    """Проверить каждый критический пакет против его нижней границы."""
    thresholds = CRITICAL_FLOORS if floors is None else floors
    return [
        FloorResult(package=package, percent=package_percent(files, package), floor=floor)
        for package, floor in thresholds.items()
    ]


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Минимальное покрытие критических пакетов по coverage.json.')
    parser.add_argument('report', nargs='?', default='coverage.json', help='Путь к coverage.json.')
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Напечатать покрытие пакетов и вернуть 1 при нарушении порога."""
    args = _parser().parse_args(argv)
    path = Path(args.report)
    try:
        payload: Any = json.loads(path.read_text(encoding='utf-8'))
    except OSError as exc:
        print(f'error не читается отчёт покрытия {path}: {type(exc).__name__}', file=sys.stderr)
        return 2
    except json.JSONDecodeError as exc:
        print(f'error некорректный JSON в {path}: {exc.msg}', file=sys.stderr)
        return 2
    files = payload.get('files') if isinstance(payload, dict) else None
    if not isinstance(files, dict):
        print(f'error в {path} нет раздела `files`', file=sys.stderr)
        return 2
    results = check_floors(files)
    failed = False
    for result in results:
        if result.percent is None:
            print(f'MISSING {result.package}: нет файлов в отчёте (порог {result.floor:.1f}%)')
            failed = True
        elif result.percent < result.floor:
            print(f'FAIL {result.package}: {result.percent:.1f}% ниже порога {result.floor:.1f}%')
            failed = True
        else:
            print(f'ok   {result.package}: {result.percent:.1f}% (порог {result.floor:.1f}%)')
    return 1 if failed else 0


if __name__ == '__main__':
    raise SystemExit(main())
