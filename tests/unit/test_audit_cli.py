"""Тесты контура аудита: пути, разбор lock-файлов, отчёты и CLI."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from devtools.audit import cli, mutation, osv, paths


def test_artifacts_live_under_logs_devtools() -> None:
    """Все отчёты аудита — в одном каталоге внутри `logs/`."""
    for target in (paths.SBOM, paths.OSV_REPORT, paths.PERF_REPORT, paths.SUMMARY_MD):
        assert paths.ARTIFACT_ROOT in target.parents
        assert 'logs' in target.parts
        assert 'devtools' in target.parts


def test_clean_removes_artifacts() -> None:
    """`clean` удаляет каталог артефактов целиком."""
    paths.ensure()
    (paths.ARTIFACT_ROOT / 'tmp.txt').write_text('x', encoding='utf-8')

    paths.clean()

    assert not paths.ARTIFACT_ROOT.exists()


def test_python_lock_is_parsed_with_versions() -> None:
    """Координаты Python берутся из registry-источников uv.lock."""
    packages = dict(osv.python_packages())

    assert packages.get('mcp')
    assert all(version for version in packages.values())


def test_npm_lock_is_parsed() -> None:
    """bun.lock (JSONC) читается, версии пакетов извлекаются."""
    packages = dict(osv.npm_packages())

    assert packages.get('katex') == '0.18.11'


def test_format_report_separates_accepted_risk() -> None:
    """Принятый риск не считается блокирующим, но виден в отчёте."""
    findings = [
        {
            'ecosystem': 'npm',
            'package': 'minimatch',
            'version': '10.2.6',
            'id': 'GHSA-g3hv-75wg-m249',
            'aliases': [],
            'summary': 'DoS',
            'fixed': ['11.0.1'],
        },
        {
            'ecosystem': 'PyPI',
            'package': 'demo',
            'version': '1.0',
            'id': 'GHSA-test',
            'aliases': [],
            'summary': 'test',
            'fixed': [],
        },
    ]

    report = osv.format_report(findings)

    assert 'ACCEPTED' in report
    assert 'demo@1.0' in report


def test_execute_writes_log_and_returns_status() -> None:
    """Команда аудита сохраняет вывод и возвращает честный статус."""
    result = cli._execute(
        'probe',
        [sys.executable, '-c', 'print("hello-audit")'],
    )

    assert result.ok is True
    assert 'hello-audit' in Path(result.log).read_text(encoding='utf-8')


def test_execute_reports_failure() -> None:
    """Ненулевой код возврата не превращается в успех."""
    result = cli._execute('probe-fail', [sys.executable, '-c', 'raise SystemExit(3)'])

    assert result.ok is False
    assert '3' in result.error


def test_summary_is_written_in_two_formats() -> None:
    """Итог прогона доступен и человеку, и скриптам."""
    results = [cli.Result(name='deps', ok=True, seconds=1.5, log=str(paths.ARTIFACT_ROOT / 'deps.log'))]

    cli._write_summary(results)

    markdown = paths.SUMMARY_MD.read_text(encoding='utf-8')
    payload = json.loads(paths.SUMMARY_JSON.read_text(encoding='utf-8'))
    assert 'deps' in markdown
    assert payload['results'][0]['ok'] is True


def test_main_clean_returns_zero(capsys: pytest.CaptureFixture[str]) -> None:
    """`clean` не требует сети и завершается успешно."""
    assert cli.main(['clean']) == 0
    assert 'Артефакты удалены' in capsys.readouterr().out


def test_packages_cover_devtools_project_locks() -> None:
    """Audit видит не только приложение, но и отдельный проект devtools/agent."""
    coordinates = set(osv.packages())

    assert ('PyPI', 'mcp', '2.3.0') in coordinates
    assert ('npm', '@playwright/mcp', '0.0.41') in coordinates


def test_accepted_risk_matches_alias() -> None:
    """Принятый риск не всплывает снова, если OSV вернул CVE как primary id."""
    assert osv.is_ignored({'id': 'CVE-2026-118764', 'aliases': ['GHSA-g3hv-75wg-m249']})
    assert not osv.is_ignored({'id': 'GHSA-other', 'aliases': []})


def test_deps_audits_root_and_devtools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """pip-audit запускается для обоих проектов: у них разные lock-файлы."""
    calls: list[tuple[str, list[str]]] = []

    def _fake_execute(name: str, args: list[str], *, quiet: bool = False) -> cli.Result:
        del quiet
        log = tmp_path / f'{name}.log'
        log.write_text('ok', encoding='utf-8')
        calls.append((name, list(args)))
        return cli.Result(name=name, ok=True, seconds=0.1, log=str(log))

    monkeypatch.setattr(cli, '_execute', _fake_execute)
    monkeypatch.setattr(paths, 'artifact', lambda name: tmp_path / name)

    result = cli._run_deps(all_groups=False)

    assert result.ok is True
    exports = [name for name, _ in calls if 'export' in name]
    assert exports == ['export-runtime', 'devtools-export-runtime']
    audits = [args for name, args in calls if name.startswith('deps')]
    assert len(audits) == 2
    assert all(args.count('-r') == 1 for args in audits)
    assert any('devtools-runtime' in arg for args in audits for arg in args)
    assert (tmp_path / 'deps.log').is_file()


def test_deps_fail_when_devtools_export_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой экспорта devtools не превращается в зелёный аудит."""

    def _fake_execute(name: str, args: list[str], *, quiet: bool = False) -> cli.Result:
        del args, quiet
        ok = name != 'devtools-export-runtime'
        return cli.Result(name=name, ok=ok, seconds=0.1, log='log', error='' if ok else 'boom')

    monkeypatch.setattr(cli, '_execute', _fake_execute)

    result = cli._run_deps(all_groups=False)

    assert result.ok is False
    assert 'экспортировать' in result.error


def test_main_clears_stale_machine_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Старый osv-report не выдаётся за результат нового прогона."""
    report = tmp_path / 'osv-report.json'
    report.write_text('stale', encoding='utf-8')
    monkeypatch.setattr(paths, 'OSV_REPORT', report)
    monkeypatch.setitem(cli._RUNNERS, 'osv', lambda: cli.Result(name='osv', ok=True, seconds=0.0, log='log'))
    monkeypatch.setattr(cli, '_write_summary', lambda _results: None)

    assert cli.main(['osv']) == 0
    assert not report.exists()


def test_mutation_targets_exist() -> None:
    """Цель мутации и тестовый набор указывают на существующие файлы дерева.

    Без этой проверки переезд модуля оставляет `make audit-mutation` красным на
    инициализации cosmic-ray, а не на мутантах.
    """
    module = paths.ROOT / mutation._MODULE
    assert module.is_file(), f'цель мутации не найдена: {module}'

    for target in mutation._TESTS.split():
        assert (paths.ROOT / target).is_file(), f'тест мутации не найден: {target}'


def test_mutation_config_names_existing_module(tmp_path: Path) -> None:
    """Сгенерированный cosmic-ray.toml ссылается на импортируемый модуль."""
    config = tmp_path / 'cosmic-ray.toml'

    mutation._config(config, module=mutation._MODULE, tests=mutation._TESTS, timeout=5.0)

    written = config.read_text(encoding='utf-8')
    assert f'module-path = "{mutation._MODULE}"' in written
    assert (paths.ROOT / mutation._MODULE).is_file()


def test_mutation_command_times_out(tmp_path: Path) -> None:
    """Зависший cosmic-ray не держит `make audit-mutation` бесконечно."""
    with pytest.raises(SystemExit, match='timed out'):
        mutation._run(
            [sys.executable, '-c', 'import time; time.sleep(2)'],
            cwd=tmp_path,
            timeout=0.1,
        )


def test_main_clears_stale_sbom(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Упавший export не оставляет старый sbom.json как свежий артефакт."""
    report = tmp_path / 'sbom.json'
    report.write_text('stale', encoding='utf-8')
    monkeypatch.setattr(paths, 'SBOM', report)
    monkeypatch.setitem(cli._RUNNERS, 'sbom', lambda: cli.Result(name='sbom', ok=True, seconds=0.0, log='log'))
    monkeypatch.setattr(cli, '_write_summary', lambda _results: None)

    assert cli.main(['sbom']) == 0
    assert not report.exists()
