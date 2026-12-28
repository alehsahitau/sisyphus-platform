"""Диагностика упавших E2E-прогонов: хвост лога сервера и список артефактов.

Сервер E2E пишет stdout в `.ui_tests/e2e-server.log`, а `_BrowserHandle` при
исключении сохраняет скриншот/URL/console-ошибки в `.ui_tests/failures/`.
Здесь эти данные попадают в терминальный отчёт и в CI-artifact, чтобы не
собирать их вручную после падения.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import pytest

_UI_TESTS = Path(__file__).resolve().parents[2] / '.ui_tests'
_SERVER_LOG = _UI_TESTS / 'e2e-server.log'
_FAILURES = _UI_TESTS / 'failures'
_TAIL_LINES = 60
_MAX_LISTED_FILES = 20


def pytest_terminal_summary(
    terminalreporter: pytest.TerminalReporter,
    exitstatus: int,
    config: Any,
) -> None:
    """Показать хвост серверного лога и артефакты, если были падения."""
    del exitstatus, config
    failed = [*terminalreporter.stats.get('failed', []), *terminalreporter.stats.get('error', [])]
    if not failed:
        return
    terminalreporter.section('E2E diagnostics')
    if _FAILURES.is_dir():
        files = sorted(path.name for path in _FAILURES.iterdir() if path.is_file())
        if files:
            preview = ', '.join(files[:_MAX_LISTED_FILES])
            suffix = ' …' if len(files) > _MAX_LISTED_FILES else ''
            terminalreporter.write_line(f'failure artifacts: {_FAILURES} ({preview}{suffix})')
    if not _SERVER_LOG.is_file():
        terminalreporter.write_line(f'server log: {_SERVER_LOG} (не создан)')
        return
    lines = _SERVER_LOG.read_text(encoding='utf-8', errors='replace').splitlines()
    tail = lines[-_TAIL_LINES:]
    terminalreporter.write_line(f'server log: {_SERVER_LOG} (последние {len(tail)} строк)')
    for line in tail:
        terminalreporter.write_line(f'  {line}')
