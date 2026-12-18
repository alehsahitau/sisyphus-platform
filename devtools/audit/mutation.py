"""Scoped mutation baseline через cosmic-ray во временной копии проекта.

Почему копия: cosmic-ray временно меняет исходники на диске. Запуск в общем
рабочем дереве мешал бы параллельной работе; здесь мутируется только temp-copy.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import subprocess
import sys
import sysconfig
import tempfile
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

_MODULE = 'src/application/runs/policy.py'
_TESTS = (
    'tests/unit/application/test_run_policy.py '
    'tests/unit/application/test_run_coordinator.py '
    'tests/unit/application/test_worker.py'
)
_COPY = ('src', 'tests', 'config', 'pyproject.toml', 'ruff.toml', 'rxconfig.py')

#: Порог mutation score в процентах: CLI `--min-score/--fail-under` или env.
_MIN_SCORE_ENV = 'SISYPHUS_MUTATION_MIN_SCORE'
_PERCENT = 100.0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Scoped mutation baseline (cosmic-ray).')
    parser.add_argument('--module', default=_MODULE, help='Модуль для мутации.')
    parser.add_argument('--tests', default=_TESTS, help='Команда pytest после python -m.')
    parser.add_argument('--timeout', type=float, default=60.0, help='Таймаут одного теста cosmic-ray, сек.')
    parser.add_argument(
        '--min-score',
        '--fail-under',
        dest='min_score',
        type=float,
        default=None,
        help=(
            'Минимальный runtime-only mutation score, %%; ниже порога — exit 1. '
            f'По умолчанию берётся из {_MIN_SCORE_ENV}, без него гейта нет.'
        ),
    )
    return parser


def _resolve_min_score(cli_value: float | None) -> float | None:
    """Вернуть порог из CLI или env и проверить диапазон процентов."""
    raw = cli_value if cli_value is not None else os.environ.get(_MIN_SCORE_ENV)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        score = float(raw)
    except (TypeError, ValueError) as exc:
        raise SystemExit(f'порог mutation score должен быть числом: {raw!r}') from exc
    if not 0.0 <= score <= _PERCENT:
        raise SystemExit(f'порог mutation score вне диапазона 0..100: {score}')
    return score


def _score(counts: Counter[str]) -> float:
    """Процент убитых мутантов от общего числа исходов."""
    total = sum(counts.values())
    return (counts.get('KILLED', 0) / total * _PERCENT) if total else 0.0


def _emit_report(raw: Counter[str], runtime: Counter[str], *, min_score: float | None) -> int:
    """Напечатать оба score и вернуть exit-код по порогу runtime-only."""
    scores: dict[str, float] = {}
    for label, counts in (('all', raw), ('runtime-only', runtime)):
        score = _score(counts)
        scores[label] = score
        print(
            f'{label}: total={sum(counts.values())} killed={counts.get("KILLED", 0)} '
            f'survived={counts.get("SURVIVED", 0)} score={score:.1f}% outcomes={dict(counts)}'
        )
    if min_score is None:
        return 0
    if scores['runtime-only'] < min_score:
        print(
            f'mutation score {scores["runtime-only"]:.1f}% ниже порога {min_score:.1f}%',
            file=sys.stderr,
        )
        return 1
    return 0


def _copy_project(target: Path) -> None:
    root = Path.cwd()
    for item in _COPY:
        source = root / item
        destination = target / item
        if source.is_dir():
            shutil.copytree(source, destination, ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
        else:
            shutil.copy2(source, destination)


def _config(path: Path, *, module: str, tests: str, timeout: float) -> None:
    python = Path(sys.executable).as_posix()
    path.write_text(
        f'''[cosmic-ray]
module-path = "{module}"
timeout = {timeout}
excluded-modules = []
test-command = "{python} -m pytest {tests} -q -p no:cov"

[cosmic-ray.distributor]
name = "local"
''',
        encoding='utf-8',
    )


def _run(command: list[str], *, cwd: Path, timeout: float | None = None) -> None:
    try:
        result = subprocess.run(  # noqa: S603 - команда формируется тестовым скриптом
            command,
            cwd=cwd,
            check=False,
            text=True,
            capture_output=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise SystemExit(f'command timed out after {timeout}s: {" ".join(command)}') from exc
    if result.returncode != 0:
        print(result.stdout[-2000:])
        print(result.stderr[-2000:], file=sys.stderr)
        raise SystemExit(f'command failed ({result.returncode}): {" ".join(command)}')


def _report(session: Path) -> tuple[Counter[str], Counter[str]]:
    connection = sqlite3.connect(session)
    try:
        rows = connection.execute(
            """
            SELECT m.operator_name, r.test_outcome
              FROM mutation_specs AS m
              JOIN work_results AS r ON r.job_id = m.job_id
            """
        ).fetchall()
    finally:
        connection.close()
    raw = Counter(str(outcome) for _, outcome in rows)
    runtime = Counter(
        str(outcome)
        for operator, outcome in rows
        # cosmic-ray мутирует и `str | None` как BitOr; это синтаксический шум,
        # а не runtime-поведение. Для run_policy других BitOr нет.
        if not str(operator).startswith('core/ReplaceBinaryOperator_BitOr_')
    )
    return raw, runtime


def _cosmic_ray_executable() -> str:
    """Найти cosmic-ray рядом с текущим интерпретатором, затем в `PATH`.

    `uv run python script.py` не гарантирует venv-каталог в `PATH` (Windows),
    поэтому сначала смотрим `sysconfig`-путь скриптов текущего окружения.
    """
    scripts_dir = Path(sysconfig.get_path('scripts'))
    for name in ('cosmic-ray', 'cosmic-ray.exe'):
        candidate = scripts_dir / name
        if candidate.exists():
            return str(candidate)
    found = shutil.which('cosmic-ray')
    if found is None:
        raise SystemExit('cosmic-ray не установлен: uv sync --frozen')
    return found


def main(argv: Sequence[str] | None = None) -> int:
    """Запустить scoped mutation baseline во временной копии проекта.

    Возвращает 1, если runtime-only score ниже порога `--min-score`/`--fail-under`
    или `SISYPHUS_MUTATION_MIN_SCORE`; без порога поведение baseline прежнее.
    """
    args = _parser().parse_args(argv)
    min_score = _resolve_min_score(args.min_score)
    cosmic_ray = _cosmic_ray_executable()

    with tempfile.TemporaryDirectory(prefix='sisyphus-mutation-') as temporary:
        target = Path(temporary)
        _copy_project(target)
        config = target / 'cosmic-ray.toml'
        session = target / '.mutation-session.sqlite'
        _config(config, module=args.module, tests=args.tests, timeout=args.timeout)
        _run([cosmic_ray, 'baseline', str(config)], cwd=target, timeout=300)
        _run([cosmic_ray, 'init', str(config), str(session), '--force'], cwd=target, timeout=300)
        # exec запускает каждый мутант отдельно; общий предел — на весь прогон,
        # чтобы зависший тест не держал `make audit-mutation` бесконечно.
        _run([cosmic_ray, 'exec', str(config), str(session)], cwd=target, timeout=args.timeout * 600)
        raw, runtime = _report(session)

    return _emit_report(raw, runtime, min_score=min_score)


if __name__ == '__main__':
    raise SystemExit(main())
