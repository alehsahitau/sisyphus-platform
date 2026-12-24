"""CLI аудита: `python -m devtools.audit <команда>`.

Команды повторяют существующие проверки проекта и не добавляют новых видов
аудита. Каждая пишет лог и, где есть, машинный отчёт в `logs/devtools/audit/`.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from devtools.audit import paths

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ['AUDITS', 'Audit', 'main']

UV = 'uv'


@dataclass(frozen=True, slots=True)
class Audit:
    """Описание одной проверки и её требований."""

    name: str
    title: str
    requires: str
    slow: bool = False


@dataclass(slots=True)
class Result:
    """Итог выполнения проверки."""

    name: str
    ok: bool
    seconds: float
    log: str
    error: str = ''


AUDITS: tuple[Audit, ...] = (
    Audit('deps', 'pip-audit: runtime приложения и devtools/agent', 'сеть'),
    Audit('deps-all', 'pip-audit: все группы обоих проектов', 'сеть'),
    Audit('osv', 'OSV: Python и npm приложения и devtools/agent', 'сеть'),
    Audit('sbom', 'CycloneDX SBOM runtime-зависимостей', '—'),
    Audit('perf', 'Performance baseline критических путей', 'PostgreSQL (частично)', slow=True),
    Audit('mutation', 'Scoped mutation baseline (cosmic-ray)', '—', slow=True),
)
_BY_NAME = {item.name: item for item in AUDITS}

#: Проверки по умолчанию: без БД и без долгих прогонов.
DEFAULT_SET = ('deps', 'deps-all', 'osv', 'sbom')


def _execute(name: str, args: Sequence[str], *, quiet: bool = False) -> Result:
    """Выполнить команду, сохранив объединённый вывод в лог проверки."""
    paths.ensure()
    started = time.monotonic()
    completed = subprocess.run(  # noqa: S603 - команды фиксированы в этом модуле
        list(args),
        cwd=paths.ROOT,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        check=False,
    )
    elapsed = time.monotonic() - started
    log_path = paths.write(f'{name}.log', f'{completed.stdout}{completed.stderr}')
    error = '' if completed.returncode == 0 else f'код {completed.returncode}'
    if not quiet:
        print(f'[{"ok" if completed.returncode == 0 else "fail"}] {name} ({elapsed:.1f}s)')
    return Result(name=name, ok=completed.returncode == 0, seconds=elapsed, log=str(log_path), error=error)


def _export_requirements(target: Path, *, all_groups: bool, project: str | None = None) -> Result:
    """Экспортировать зависимости из lock-файла для pip-audit."""
    args = [UV, 'export', '--format', 'requirements.txt', '--no-hashes', '--no-emit-project', '-o', str(target)]
    if project:
        args += ['--project', project]
    args.append('--all-groups' if all_groups else '--no-dev')
    prefix = 'devtools-' if project else ''
    name = f'{prefix}{"export-all" if all_groups else "export-runtime"}'
    return _execute(name, args, quiet=True)


def _run_deps(*, all_groups: bool) -> Result:
    """pip-audit по каждому проекту отдельно: у них разные lock и версии пакетов."""
    name = 'deps-all' if all_groups else 'deps'
    projects = (
        ('root', None, paths.REQUIREMENTS_ALL if all_groups else paths.REQUIREMENTS_RUNTIME),
        (
            'devtools',
            'devtools/agent',
            paths.REQUIREMENTS_DEVTOOLS_ALL if all_groups else paths.REQUIREMENTS_DEVTOOLS_RUNTIME,
        ),
    )
    exports: list[Result] = []
    for _, project, target in projects:
        export = _export_requirements(target, all_groups=all_groups, project=project)
        if not export.ok:
            return Result(
                name=name,
                ok=False,
                seconds=export.seconds,
                log=export.log,
                error='не удалось экспортировать зависимости',
            )
        exports.append(export)

    # Принятые риски orjson 3.13.0 и pillow 13.0.0 (dev-зависимость):
    # фикса вверх по потоку нет; обоснование и дата пересмотра — в `devtools/audit/osv.py`.
    ignore_args: list[str] = []
    for advisory in (
        'PYSEC-2026-4403',
        'PYSEC-2026-4404',
        'PYSEC-2026-4405',
        'PYSEC-2026-4406',
        'CVE-2026-137940',
    ):
        ignore_args += ['--ignore-vuln', advisory]

    results = [
        _execute(
            f'{name}-{label}',
            [UV, 'run', 'pip-audit', '-r', str(target), '--progress-spinner', 'off', *ignore_args],
        )
        for label, _, target in projects
    ]
    # Два окружения не ставятся вместе (разные версии общих пакетов), поэтому
    # запускаем pip-audit раздельно и склеиваем логи для одного артефакта.
    combined = paths.write(
        f'{name}.log',
        '\n'.join(
            f'===== {label} =====\n{Path(result.log).read_text(encoding="utf-8", errors="replace")}'
            for (label, _, _), result in zip(projects, results, strict=True)
        ),
    )
    failed = [item.name for item in results if not item.ok]
    return Result(
        name=name,
        ok=not failed,
        seconds=sum(item.seconds for item in [*exports, *results]),
        log=str(combined),
        error=f'провалены: {", ".join(failed)}' if failed else '',
    )


def _run_osv() -> Result:
    """OSV-аудит Python и npm с записью машинного отчёта."""
    from devtools.audit import osv  # noqa: PLC0415 - модуль тянет сети только при вызове

    paths.ensure()
    started = time.monotonic()
    try:
        findings = osv.collect()
    except Exception as exc:  # noqa: BLE001 - сеть/API недоступны: честный fail
        elapsed = time.monotonic() - started
        log_path = paths.write('osv.log', f'OSV недоступен: {type(exc).__name__}: {exc}\n')
        print(f'[fail] osv ({elapsed:.1f}s)')
        return Result('osv', False, elapsed, str(log_path), type(exc).__name__)
    blocking = [item for item in findings if not osv.is_ignored(item)]
    paths.write('osv-report.json', json.dumps(findings, ensure_ascii=False, indent=2))
    log_path = paths.write('osv.log', osv.format_report(findings))
    elapsed = time.monotonic() - started
    print(f'[{"ok" if not blocking else "fail"}] osv ({elapsed:.1f}s)')
    return Result('osv', not blocking, elapsed, str(log_path), '' if not blocking else 'есть уязвимости')


def _run_sbom() -> Result:
    """CycloneDX SBOM runtime-зависимостей."""
    return _execute(
        'sbom',
        [UV, 'export', '--format', 'cyclonedx1.5', '--no-dev', '--no-emit-project', '-o', str(paths.SBOM)],
    )


def _run_perf() -> Result:
    """Замер критических путей с JSON-отчётом в каталоге аудита."""
    return _execute(
        'perf',
        [UV, 'run', 'python', '-m', 'devtools.audit.perf', '--json', str(paths.PERF_REPORT)],
    )


def _run_mutation() -> Result:
    """Scoped mutation baseline; отчёт — stdout в логе."""
    result = _execute('mutation', [UV, 'run', 'python', '-m', 'devtools.audit.mutation'])
    if result.ok:
        source = paths.artifact('mutation.log')
        shutil.move(str(source), str(paths.MUTATION_LOG))
        result.log = str(paths.MUTATION_LOG)
    return result


_RUNNERS = {
    'deps': lambda: _run_deps(all_groups=False),
    'deps-all': lambda: _run_deps(all_groups=True),
    'osv': _run_osv,
    'sbom': _run_sbom,
    'perf': _run_perf,
    'mutation': _run_mutation,
}

#: Машинные отчёты, которые нельзя оставлять от прошлого прогона: summary может
#: говорить fail, а старый артефакт выглядит как свежий результат.
_MACHINE_REPORTS: dict[str, tuple[str, ...]] = {
    'deps': ('REQUIREMENTS_RUNTIME', 'REQUIREMENTS_DEVTOOLS_RUNTIME'),
    'deps-all': ('REQUIREMENTS_ALL', 'REQUIREMENTS_DEVTOOLS_ALL'),
    'osv': ('OSV_REPORT',),
    'perf': ('PERF_REPORT',),
    'sbom': ('SBOM',),
}


def _clean_machine_reports(names: Sequence[str]) -> None:
    """Удалить отчёты выбранных проверок перед запуском."""
    for name in names:
        for attribute in _MACHINE_REPORTS.get(name, ()):
            getattr(paths, attribute).unlink(missing_ok=True)


def _write_summary(results: Sequence[Result]) -> None:
    """Записать человекочитаемый и машинный итог прогона."""
    paths.ensure()
    now = datetime.now(tz=UTC).isoformat(timespec='seconds')
    lines = ['# Аудит проекта', '', f'Дата: {now}', '', '| Проверка | Статус | Время, с | Лог |', '|---|---|---|---|']
    for item in results:
        status = 'ok' if item.ok else f'fail ({item.error})'
        lines.append(f'| {item.name} | {status} | {item.seconds:.1f} | `{item.log}` |')
    failed = [item.name for item in results if not item.ok]
    lines += ['', f'Итог: {"все проверки зелёные" if not failed else "провалены: " + ", ".join(failed)}', '']
    paths.write('summary.md', '\n'.join(lines))
    paths.write(
        'summary.json',
        json.dumps({'date': now, 'results': [asdict(item) for item in results]}, ensure_ascii=False, indent=2),
    )


def _print_list() -> None:
    """Показать доступные проверки и их требования."""
    print('Доступные проверки:')
    for item in AUDITS:
        marker = ' (долго)' if item.slow else ''
        print(f'  {item.name:<10} {item.title} — требует: {item.requires}{marker}')
    print('\nПо умолчанию `run` выполняет: ' + ', '.join(DEFAULT_SET))


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Разобрать аргументы CLI."""
    parser = argparse.ArgumentParser(prog='python -m devtools.audit', description='Аудит проекта Sisyphus.')
    parser.add_argument('command', choices=('run', 'list', 'clean', *_BY_NAME), nargs='?', default='run')
    parser.add_argument('--with-perf', action='store_true', help='добавить performance baseline к run')
    parser.add_argument('--with-mutation', action='store_true', help='добавить mutation baseline к run')
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа: выполнить выбранные проверки и записать итог."""
    args = _parse_args(argv)
    if args.command == 'list':
        _print_list()
        return 0
    if args.command == 'clean':
        paths.clean()
        print(f'Артефакты удалены: {paths.ARTIFACT_ROOT}')
        return 0

    if args.command == 'run':
        names = list(DEFAULT_SET)
        if args.with_perf:
            names.append('perf')
        if args.with_mutation:
            names.append('mutation')
    else:
        names = [args.command]

    _clean_machine_reports(names)
    results = [_RUNNERS[name]() for name in names]
    _write_summary(results)
    print(f'Итог: {paths.SUMMARY_MD}')
    return 0 if all(item.ok for item in results) else 1


if __name__ == '__main__':
    sys.exit(main())
