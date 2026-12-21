"""Проверки scope и preflight не маскируют блокировки."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from sisyphus_devtools import commands, db
from sisyphus_devtools.environment import Environment, RunOutcome, Tool
from sisyphus_devtools.report import Check, Result


def test_fast_scope_runs_expected_steps() -> None:
    names = [name for name, _ in commands.FAST_STEPS]
    assert names == ['lint', 'format', 'types', 'tests']


def test_fast_scope_typecheck_uses_ty() -> None:
    steps = dict(commands.FAST_STEPS)
    assert steps['types'] == ['run', 'ty', 'check', 'src', 'tests']


def test_unknown_scope_fails() -> None:
    result = commands.check(scope='all')
    assert (result.status, result.reason) == ('failed', 'unknown_scope')


def test_ui_scope_respects_blocked_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    blocked = Result(operation='ui-check', status='blocked', reason='port_in_use')
    monkeypatch.setattr(commands, 'ui_preflight', lambda: (blocked, {'port_8913': 'busy'}))
    result = commands.check(scope='ui')
    assert (result.status, result.reason) == ('blocked', 'port_in_use')


def test_doctor_redacts_dsn(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env = Environment(repo_root=tmp_path)
    monkeypatch.setattr(commands, 'detect_environment', lambda: env)
    monkeypatch.setattr(commands, '_lock_checks', lambda _env: [])
    monkeypatch.setattr(commands, '_client_checks', lambda: [])
    monkeypatch.setattr(commands, 'phoenix_health', lambda: {'reachable': False, 'latency_ms': 1})

    def boom() -> None:
        raise db.DatabaseUnavailableError('postgresql://user:secret@localhost/db')

    monkeypatch.setattr(db, 'open_connection', boom)
    result = commands.doctor()
    serialized = json.dumps(result.as_dict(), ensure_ascii=False)
    assert 'user:secret' not in serialized
    assert '<redacted>' in serialized


def test_fast_scope_reports_skipped_counts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / 'tests.log'
    log.write_text('5 passed, 2 skipped in 1.2s', encoding='utf-8')
    monkeypatch.setattr(commands, 'repo_root', lambda: tmp_path)
    check = Check(name='tests', status='ok', exit_code=0, log=str(log.relative_to(tmp_path)))
    monkeypatch.setattr(commands, '_run_steps', lambda _steps, _timeout: ([check], [log]))
    result = commands.check(scope='fast')
    assert result.status == 'ok'
    assert result.details['pytest_counts']['skipped'] == 2
    assert result.artifacts == ['tests.log']


def test_long_log_keeps_head_and_tail(tmp_path: Path) -> None:
    """Длинный лог режется по строкам, а не по символам: traceback в хвосте цел."""
    lines = [f'line {index}' for index in range(1000)]
    lines[0] = 'first-line'
    lines[-1] = 'last-line contact user@example.com'
    path = commands._write_sanitized_log(tmp_path, 'check', '\n'.join(lines))

    text = path.read_text(encoding='utf-8')
    assert 'first-line' in text
    assert 'last-line' in text
    assert 'user@example.com' not in text
    assert '<email>' in text
    assert '…обрезано строк:' in text
    assert len(text.splitlines()) <= commands.MAX_LOG_LINES + 1


def _stub_steps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, step_name: str) -> dict[str, object]:
    """Заменить выполнение шагов и вернуть захваченные параметры."""
    log = tmp_path / f'{step_name}.log'
    log.write_text('1 passed in 0.1s', encoding='utf-8')
    monkeypatch.setattr(commands, 'repo_root', lambda: tmp_path)
    captured: dict[str, object] = {}

    def _fake(steps: Sequence[tuple[str, list[str]]], timeout: float) -> tuple[list[Check], list[Path]]:
        captured['steps'] = [(name, list(command)) for name, command in steps]
        captured['timeout'] = timeout
        check = Check(name=step_name, status='ok', exit_code=0, log=log.name)
        return [check], [log]

    monkeypatch.setattr(commands, '_run_steps', _fake)
    monkeypatch.setattr(commands, '_missing_requirements', lambda _profile: [])
    return captured


def test_profiles_match_config() -> None:
    """Шаги и таймауты берутся из config/profiles.toml, а не из констант."""
    fast = commands.load_profile('fast')
    ui = commands.load_profile('ui')

    assert fast.steps == ('lint', 'format', 'types', 'tests')
    assert fast.requires == ('uv',)
    assert fast.timeout_seconds == 900
    assert ui.steps == ('ui',)
    assert ui.timeout_seconds == 1800


def test_fast_scope_uses_profile_steps_and_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`check --scope fast` не игнорирует профиль."""
    captured = _stub_steps(monkeypatch, tmp_path, step_name='tests')

    result = commands.check('fast')

    assert result.status == 'ok'
    assert captured['timeout'] == 900
    steps = captured['steps']
    assert isinstance(steps, list)
    assert [name for name, _ in steps] == ['lint', 'format', 'types', 'tests']


def test_ui_scope_uses_profile_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """UI-приёмка получает 1800 секунд из профиля, а не 900 из старого default."""
    monkeypatch.setattr(commands, 'ui_preflight', lambda: (None, {'port_8913': 'free'}))
    monkeypatch.setattr('sisyphus_devtools.ui_session.read_lock', lambda: None)
    captured = _stub_steps(monkeypatch, tmp_path, step_name='ui')

    result = commands.check('ui')

    assert result.status == 'ok'
    assert result.details['timeout_seconds'] == 1800
    assert captured['timeout'] == 1800


def test_explicit_timeout_overrides_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Явный --timeout перекрывает значение из профиля."""
    captured = _stub_steps(monkeypatch, tmp_path, step_name='tests')

    result = commands.check('fast', timeout=42.0)

    assert result.status == 'ok'
    assert captured['timeout'] == 42.0


def test_check_blocks_when_requirement_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отсутствующий инструмент — blocked, а не упавший шаг."""
    monkeypatch.setattr(commands, '_missing_requirements', lambda _profile: ['uv'])

    result = commands.check('fast')

    assert (result.status, result.reason) == ('blocked', 'missing_requirement')
    assert result.details['missing'] == ['uv']


def test_invalid_profile_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    """Битый профиль не превращается в traceback."""
    monkeypatch.setattr(commands, 'load_profile', lambda _scope: (_ for _ in ()).throw(ValueError('bad')))

    result = commands.check('fast')

    assert (result.status, result.reason) == ('failed', 'profile_invalid')
    assert 'bad' in result.details['error']


def _git_environment(tmp_path: Path) -> Environment:
    (tmp_path / '.git').mkdir()
    return Environment(repo_root=tmp_path, tools={'git': Tool(name='git', path='git')})


def _outcome(argv: list[str], stdout: str = '') -> RunOutcome:
    return RunOutcome(argv=argv, returncode=0, stdout=stdout, stderr='', duration_ms=1)


def test_git_index_ok_when_diff_empty(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Пустой список изменений индекса — штатное состояние."""
    env = _git_environment(tmp_path)
    monkeypatch.setattr(commands, 'run', lambda argv, *, cwd, timeout: _outcome(argv))

    check = commands._git_index_check(env)

    assert check.status == 'ok'
    assert 'совпадает' in check.detail


def test_git_index_warns_with_count_and_samples(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Расхождение индекса с HEAD — warn с числом путей и примерами."""
    env = _git_environment(tmp_path)
    stat_stdout = ' src/a.py | 1 +\n src/b.py | 1 +\n 2 files changed, 2 insertions(+)\n'

    def fake_run(argv: list[str], *, cwd: Path, timeout: float) -> RunOutcome:
        return _outcome(argv, stat_stdout if '--stat' in argv else 'src/a.py\nsrc/b.py\n')

    monkeypatch.setattr(commands, 'run', fake_run)

    check = commands._git_index_check(env)

    assert check.status == 'warn'
    assert '2 пути' in check.detail
    assert 'git diff --cached HEAD --ignore-space-at-eol' in check.detail
    assert 'примеры: src/a.py, src/b.py' in check.detail


def test_git_index_blocks_without_git(tmp_path: Path) -> None:
    """Без git проверка не выдаёт себя за успех."""
    env = Environment(repo_root=tmp_path)

    check = commands._git_index_check(env)

    assert check.status == 'blocked'
    assert 'не найден' in check.detail


def test_git_index_skips_outside_repository(tmp_path: Path) -> None:
    """Вне git-репозитория проверка пропускается, а не падает."""
    env = Environment(repo_root=tmp_path, tools={'git': Tool(name='git', path='git')})

    check = commands._git_index_check(env)

    assert check.status == 'skipped'
    assert 'git-репозиторий' in check.detail


def test_doctor_surfaces_git_index_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Warn попадает в общий статус и в список предупреждений."""
    env = Environment(repo_root=tmp_path)
    monkeypatch.setattr(commands, 'detect_environment', lambda: env)
    monkeypatch.setattr(commands, '_tool_checks', lambda _env: [])
    monkeypatch.setattr(commands, '_lock_checks', lambda _env: [])
    monkeypatch.setattr(commands, '_runtime_checks', lambda _env: [])
    monkeypatch.setattr(commands, '_client_checks', lambda: [])
    monkeypatch.setattr(
        commands,
        '_git_index_check',
        lambda _env: Check(name='git:index', status='warn', detail='индекс расходится с HEAD'),
    )

    result = commands.doctor()

    assert (result.status, result.reason) == ('warn', 'warning')
    assert 'git:index' in result.details['warnings']
