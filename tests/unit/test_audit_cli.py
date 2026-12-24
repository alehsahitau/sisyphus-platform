"""Тесты контура аудита: пути, разбор lock-файлов, отчёты и CLI."""

from __future__ import annotations

import json
import re
import sys
import tomllib
from collections import Counter
from pathlib import Path

import pytest
from devtools.audit import cli, mutation, osv, paths

_VERSION_FORMAT = re.compile(r'^\d[0-9A-Za-z.+!_-]*$')


def _registry_versions(lock_path: Path) -> dict[str, str]:
    """Независимо прочитать registry-пакеты uv.lock для сверки парсера."""
    data = tomllib.loads(lock_path.read_text(encoding='utf-8'))
    return {pkg['name']: pkg['version'] for pkg in data.get('package', []) if 'registry' in (pkg.get('source') or {})}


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
    """Координаты Python берутся из registry-источников uv.lock и совпадают с lock."""
    packages = dict(osv.python_packages())
    lock_versions = _registry_versions(paths.ROOT / 'uv.lock')

    assert packages == lock_versions
    assert 'mcp' in packages
    assert all(_VERSION_FORMAT.fullmatch(version) for version in packages.values())


def test_npm_lock_is_parsed() -> None:
    """bun.lock (JSONC) читается; версия пакета совпадает с записью в lock-файле."""
    packages = dict(osv.npm_packages())
    raw = (paths.ROOT / 'reflex.lock' / 'bun.lock').read_text(encoding='utf-8')

    assert packages
    assert 'katex' in packages
    assert all(_VERSION_FORMAT.fullmatch(version) for version in packages.values())
    assert f'katex@{packages["katex"]}' in raw


def test_python_lock_parser_uses_registry_sources_only(tmp_path: Path) -> None:
    """Локальный/editable-пакет не попадает в координаты PyPI."""
    lock = tmp_path / 'uv.lock'
    lock.write_text(
        'version = 1\n'
        '[[package]]\nname = "demo"\nversion = "1.2.3"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
        '[[package]]\nname = "local"\nversion = "0.1.0"\nsource = { editable = "." }\n',
        encoding='utf-8',
    )

    assert osv.python_packages(lock) == [('demo', '1.2.3')]


def test_npm_lock_parser_handles_jsonc_and_skips_non_versions(tmp_path: Path) -> None:
    """Trailing comma допустим; workspace/latest-координаты пропускаются."""
    lock = tmp_path / 'bun.lock'
    lock.write_text(
        '{\n'
        '  "lockfileVersion": 2,\n'
        '  "packages": {\n'
        '    "demo": ["demo@1.2.3", ""],\n'
        '    "workspace": ["ws@workspace:.", ""],\n'
        '    "latest": ["tool@latest", ""],\n'
        '    "empty": [],\n'
        '  },\n'
        '}\n',
        encoding='utf-8',
    )

    assert osv.npm_packages(lock) == [('demo', '1.2.3')]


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
    """Audit видит оба проекта; версии совпадают с записями их lock-файлов."""
    coordinates = set(osv.packages())

    python_expected: set[tuple[str, str, str]] = set()
    for lock in osv.PYTHON_LOCKS:
        python_expected.update(('PyPI', name, version) for name, version in _registry_versions(lock).items())
    assert {item for item in coordinates if item[0] == 'PyPI'} == python_expected

    npm_expected: set[tuple[str, str, str]] = set()
    for lock in osv.NPM_LOCKS:
        raw = lock.read_text(encoding='utf-8')
        parsed = osv.npm_packages(lock)
        assert parsed
        for name, version in parsed:
            assert f'{name}@{version}' in raw
            npm_expected.add(('npm', name, version))
    assert {item for item in coordinates if item[0] == 'npm'} == npm_expected

    package_names = {(ecosystem, name) for ecosystem, name, _version in coordinates}
    assert ('PyPI', 'mcp') in package_names
    assert ('npm', '@playwright/mcp') in package_names


def test_accepted_risk_matches_alias() -> None:
    """Принятый риск не всплывает снова, если OSV вернул CVE как primary id."""
    assert osv.is_ignored({'id': 'CVE-2026-118764', 'aliases': ['GHSA-g3hv-75wg-m249']})
    assert osv.is_ignored({'id': 'GHSA-rr9w-vmjp-9cg9', 'aliases': []})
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


def test_mutation_score_is_percentage_of_killed() -> None:
    """Score считается от всех исходов; пустая сессия даёт 0%."""
    assert mutation._score(Counter()) == 0.0
    assert mutation._score(Counter({'KILLED': 3, 'SURVIVED': 1})) == 75.0


def test_mutation_parser_accepts_threshold_and_alias() -> None:
    """Порог задаётся `--min-score` или `--fail-under`; без него гейта нет."""
    assert mutation._parser().parse_args(['--min-score', '80']).min_score == 80.0
    assert mutation._parser().parse_args(['--fail-under', '65.5']).min_score == 65.5
    assert mutation._parser().parse_args([]).min_score is None


def test_mutation_min_score_reads_env_and_validates(monkeypatch: pytest.MonkeyPatch) -> None:
    """Env-конфиг работает как альтернатива CLI и отклоняет нечисло."""
    monkeypatch.setenv('SISYPHUS_MUTATION_MIN_SCORE', '70')
    assert mutation._resolve_min_score(None) == 70.0
    monkeypatch.setenv('SISYPHUS_MUTATION_MIN_SCORE', 'abc')
    with pytest.raises(SystemExit, match='числом'):
        mutation._resolve_min_score(None)
    with pytest.raises(SystemExit, match='диапазона'):
        mutation._resolve_min_score(150.0)


def test_mutation_report_enforces_runtime_score_threshold(capsys: pytest.CaptureFixture[str]) -> None:
    """Порог проверяется по runtime-only score; ниже порога — exit 1."""
    raw = Counter({'KILLED': 4, 'SURVIVED': 6})
    runtime = Counter({'KILLED': 1, 'SURVIVED': 1})

    assert mutation._emit_report(raw, runtime, min_score=None) == 0
    assert mutation._emit_report(raw, runtime, min_score=50.0) == 0
    assert mutation._emit_report(raw, runtime, min_score=80.0) == 1
    assert 'ниже порога' in capsys.readouterr().err


def test_mutation_main_returns_nonzero_below_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI возвращает ненулевой код при регрессе и 0 без порога."""
    monkeypatch.delenv('SISYPHUS_MUTATION_MIN_SCORE', raising=False)
    monkeypatch.setattr(mutation, '_cosmic_ray_executable', lambda: 'cosmic-ray')
    monkeypatch.setattr(mutation, '_copy_project', lambda target: None)
    monkeypatch.setattr(mutation, '_config', lambda *args, **kwargs: None)
    monkeypatch.setattr(mutation, '_run', lambda *args, **kwargs: None)
    monkeypatch.setattr(
        mutation,
        '_report',
        lambda session: (Counter({'KILLED': 1, 'SURVIVED': 3}), Counter({'KILLED': 1, 'SURVIVED': 3})),
    )

    assert mutation.main(['--fail-under', '50']) == 1
    assert mutation.main(['--min-score', '10']) == 0
    assert mutation.main([]) == 0
