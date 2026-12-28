"""Контракт E2E-инфраструктуры: владение процессами, TARGET и диагностика.

Тесты E2E не убивают слушателей по порту, не поднимают собственный сервер в
обход общего `stack` и не возвращаются к глобальному `_kill_port_listener`:
остановка идёт только по собственному PID/группе процессов из harness.
"""

from __future__ import annotations

import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_E2E = _ROOT / 'tests' / 'e2e'
_HARNESS = _E2E / '_harness.py'
_MAKEFILE = _ROOT / 'Makefile'


def _e2e_files() -> list[Path]:
    return sorted(path for path in _E2E.glob('*.py') if path.name != '__init__.py')


def _test_modules() -> list[Path]:
    return sorted(_E2E.glob('test_*.py'))


def _root_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f'{_root_name(node.value)}.{node.attr}'
    return ''


def test_no_global_port_kill_or_netstat_in_e2e() -> None:
    """В tests/e2e нет глобального kill по порту и чтения netstat."""
    for path in _e2e_files():
        text = path.read_text(encoding='utf-8')
        relative = path.relative_to(_ROOT).as_posix()
        assert '_kill_port_listener' not in text, relative
        assert 'netstat' not in text.lower(), relative
        if path != _HARNESS:
            assert 'taskkill' not in text.lower(), relative


def test_taskkill_uses_own_tree_not_port() -> None:
    """Единственный taskkill — по собственному PID с /T в harness."""
    text = _HARNESS.read_text(encoding='utf-8')

    assert '_windows_taskkill_tree' in text
    assert "[taskkill, '/F', '/T', '/PID', str(pid)]" in text
    assert ':8913' not in text
    assert "endswith(':8913')" not in text


def test_e2e_test_modules_do_not_spawn_own_server() -> None:
    """Тестовые модули используют общий stack, а не запускают сервер сами."""
    forbidden_calls = {'Popen', 'run', 'call', 'check_call', 'check_output'}
    for path in _test_modules():
        text = path.read_text(encoding='utf-8')
        tree = ast.parse(text, filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in forbidden_calls:
                owner = _root_name(func.value)
                assert owner not in {'subprocess', 'os'}, (
                    f'{path.relative_to(_ROOT)}:{node.lineno}: собственный запуск процесса {owner}.{func.attr}'
                )
        assert 'src.ui_reflex.run' not in text, path.relative_to(_ROOT)


def test_e2e_tests_use_harness_context_managers() -> None:
    """Браузерные сценарии открывают страницы через context manager harness."""
    for path in _test_modules():
        text = path.read_text(encoding='utf-8')
        relative = path.relative_to(_ROOT).as_posix()
        assert '_open_page(' not in text, relative
        assert '_open_two_pages(' not in text, relative
        if 'sync_playwright' in text:
            assert 'open_page(' in text or 'open_two_pages(' in text, relative
    conftest = (_E2E / 'conftest.py').read_text(encoding='utf-8')
    assert 'pytest_terminal_summary' in conftest
    assert 'stack_processes' in conftest
    assert 'acquire_session_lock' in conftest


def test_harness_owns_lock_logs_and_failure_artifacts() -> None:
    """Harness держит session-lock, файловые логи, failure-артефакты и target DSN."""
    text = _HARNESS.read_text(encoding='utf-8')

    for token in (
        "'e2e.lock'",
        "'e2e-server.log'",
        "'e2e-worker.log'",
        "'failures'",
        'def acquire_session_lock(',
        'def stop_process(',
        'def child_env(',
        'e2e_db.scrub_db_env(',
        'def open_page(',
        'def open_two_pages(',
        'def format_terminal_summary(',
    ):
        assert token in text, token


def test_e2e_has_no_dev_dsn_fallback() -> None:
    """E2E-модули не берут DATABASE_URL/dotenv и не содержат захардкоженный dev-DSN."""
    for path in _e2e_files():
        text = path.read_text(encoding='utf-8')
        relative = path.relative_to(_ROOT).as_posix()
        for token in ('_dotenv_dsn', '_DEFAULT_DSN', 'sisyphus_pass', 'sisyphus_dev'):
            assert token not in text, f'{relative}: {token}'
    acceptance = (_E2E / 'test_reflex_worker_acceptance.py').read_text(encoding='utf-8')
    assert "os.getenv('DATABASE_URL'" not in acceptance
    assert 'resolve_env_files' not in acceptance
    conftest = (_E2E / 'conftest.py').read_text(encoding='utf-8')
    assert 'e2e_database_url' in conftest
    assert 'ensure_target_not_dev' in conftest
    assert 'skip_hint_message' in conftest


def test_makefile_test_ui_uses_e2e_runner_without_bash() -> None:
    """`make test-ui` идёт через runner изолированной БД и поддерживает TARGET."""
    text = _MAKEFILE.read_text(encoding='utf-8')

    assert 'ifeq ($(strip $(TARGET)),)' in text
    assert '$(UV) run python -m scripts.dev.e2e_runner' in text
    assert '$(UV) run python -m scripts.dev.e2e_runner --target "$(TARGET)"' in text
    assert '$(UV) run pytest tests/unit -m browser --require-ui' in text

    start = text.index('ifeq ($(strip $(TARGET)),)')
    end = text.index('endif', start)
    block = text[start : end + len('endif')]
    for marker in ('&&', '$(shell', 'export '):
        assert marker not in block, marker
