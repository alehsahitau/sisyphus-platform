"""Unit-тесты E2E-harness: lock, логи, владение процессами и артефакты падений."""

from __future__ import annotations

import contextlib
import json
import os
import socket
import sys
import time
import types
from pathlib import Path
from typing import Any

import pytest

from tests.e2e import _harness

_DEAD_TOKEN = 'dead-token'  # noqa: S105 - тестовый маркер lock
_FOREIGN_TOKEN = 'foreign-token'  # noqa: S105 - тестовый маркер lock
_SYMBOL_TOKEN = 't'  # noqa: S105 - тестовый маркер lock


def _fake_slack_token(suffix: str) -> str:
    """Собрать тестовый токен конкатенацией, чтобы сканер секретов не считал литерал секретом."""
    return 'xox' + 'b-' + suffix


def _test_env() -> dict[str, str]:
    return {**os.environ, 'PYTHONIOENCODING': 'utf-8', 'PYTHONUNBUFFERED': '1'}


def _write_lock(path: Path, **overrides: Any) -> None:
    payload: dict[str, Any] = {
        'pid': os.getpid(),
        'start_time': _harness.process_start_marker(os.getpid()) or '',
        'boot_id': _harness.boot_id(),
        'host': socket.gethostname(),
        'port': _harness.DEFAULT_PORT,
        'db': 'sisyphus_dev',
        'token': 'existing-token',
        'created_at': '2026-01-01T00:00:00+00:00',
    }
    payload.update(overrides)
    path.write_text(json.dumps(payload, ensure_ascii=False) + '\n', encoding='utf-8')


def test_session_lock_records_owner_without_dsn(tmp_path: Path) -> None:
    path = tmp_path / 'e2e.lock'

    with _harness.session_lock(path=path, port=_harness.DEFAULT_PORT, db_name='sisyphus_dev') as lock:
        data = json.loads(path.read_text(encoding='utf-8'))

        assert data['pid'] == os.getpid()
        assert data['port'] == _harness.DEFAULT_PORT
        assert data['db'] == 'sisyphus_dev'
        assert data['host'] == socket.gethostname()
        assert data['start_time']
        assert data['token'] == lock.token
        assert 'password' not in data
        assert 'secret' not in json.dumps(data)

    assert not path.exists()


def test_session_lock_rejects_live_owner_and_does_not_remove_lock(tmp_path: Path) -> None:
    path = tmp_path / 'e2e.lock'
    first = _harness.acquire_session_lock(path=path, port=_harness.DEFAULT_PORT, db_name='sisyphus_dev')
    try:
        with pytest.raises(_harness.E2ELockBusyError) as error:
            _harness.acquire_session_lock(path=path, port=_harness.DEFAULT_PORT, db_name='sisyphus_dev')

        assert str(os.getpid()) in str(error.value)
        assert 'sisyphus_dev' in str(error.value)
        assert path.exists()
    finally:
        assert first.release() is True
    assert not path.exists()


def test_session_lock_reclaims_dead_owner(tmp_path: Path) -> None:
    path = tmp_path / 'e2e.lock'
    _write_lock(path, pid=2_147_483_647, start_time='', token=_DEAD_TOKEN)

    lock = _harness.acquire_session_lock(path=path, port=_harness.DEFAULT_PORT, db_name='sisyphus_dev')
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        assert data['pid'] == os.getpid()
        assert data['token'] != _DEAD_TOKEN
    finally:
        lock.release()


def test_lock_is_stale_detects_pid_reuse_and_keeps_live_pid() -> None:
    base = {
        'pid': os.getpid(),
        'boot_id': '',
        'host': socket.gethostname(),
        'port': _harness.DEFAULT_PORT,
        'db': 'sisyphus_dev',
        'token': 'token',
        'created_at': 'now',
    }
    live = _harness.LockInfo(start_time=_harness.process_start_marker(os.getpid()) or 'same', **base)
    reused = _harness.LockInfo(start_time='different-start-time', **base)

    assert not _harness.lock_is_stale(live)
    if live.start_time:
        assert _harness.lock_is_stale(reused)


def test_lock_is_stale_respects_remote_host_and_boot_id(monkeypatch: pytest.MonkeyPatch) -> None:
    info = _harness.LockInfo(
        pid=os.getpid(),
        start_time='x',
        boot_id='boot-a',
        host='other-host',
        port=_harness.DEFAULT_PORT,
        db='db',
        token=_SYMBOL_TOKEN,
        created_at='now',
    )

    assert not _harness.lock_is_stale(info, current_host='this-host')

    local = _harness.LockInfo(
        pid=os.getpid(),
        start_time='x',
        boot_id='boot-a',
        host='this-host',
        port=_harness.DEFAULT_PORT,
        db='db',
        token=_SYMBOL_TOKEN,
        created_at='now',
    )
    monkeypatch.setattr(_harness, 'boot_id', lambda: 'boot-b')
    assert _harness.lock_is_stale(local, current_host='this-host')


def test_release_does_not_remove_foreign_lock(tmp_path: Path) -> None:
    path = tmp_path / 'e2e.lock'
    lock = _harness.acquire_session_lock(path=path, port=_harness.DEFAULT_PORT, db_name='db')
    _write_lock(path, pid=2_147_483_647, token=_FOREIGN_TOKEN)

    assert lock.release() is False
    data = json.loads(path.read_text(encoding='utf-8'))
    assert data['token'] == _FOREIGN_TOKEN


def test_corrupt_old_lock_is_reclaimed_but_fresh_corrupt_is_busy(tmp_path: Path) -> None:
    path = tmp_path / 'e2e.lock'
    path.write_text('not-json', encoding='utf-8')
    old = time.time() - 60
    os.utime(path, (old, old))

    lock = _harness.acquire_session_lock(path=path, port=_harness.DEFAULT_PORT, db_name='db')
    lock.release()

    path.write_text('not-json', encoding='utf-8')
    with pytest.raises(_harness.E2ELockBusyError):
        _harness.acquire_session_lock(path=path, port=_harness.DEFAULT_PORT, db_name='db')


def test_database_name_and_sanitize_do_not_leak_secrets() -> None:
    dsn = 'postgresql+asyncpg://sisyphus_user:super-secret@localhost:5432/sisyphus_dev?sslmode=disable'
    assert _harness.database_name(dsn) == 'sisyphus_dev'
    assert _harness.database_name('sqlite:///tmp/x.db') == ''

    slack_token = _fake_slack_token('123-secret')
    raw = f'error {dsn} token={slack_token} path=/share/abcdef https://example.test/cb?token=query-secret&x=1'
    cleaned = _harness.sanitize_text(raw)
    for secret in ('super-secret', slack_token, '/share/abcdef', 'query-secret'):
        assert secret not in cleaned
    assert '<redacted>' in cleaned
    assert '<token>' in cleaned


def test_process_log_flushes_bounds_tail_and_file(tmp_path: Path) -> None:
    path = tmp_path / 'server.log'
    log = _harness.ProcessLog(path, max_bytes=20, tail_lines=3)
    log.open()
    try:
        log.write_line('first-line')
        assert 'first-line' in path.read_text(encoding='utf-8')
        log.write_line('second-line')
        log.write_line('third-line')
        log.write_line('fourth-line')

        content = path.read_text(encoding='utf-8')
        assert 'second-line' not in content
        assert 'усечён' in content
        tail = log.tail(lines=3)
        assert 'third-line' in tail or 'fourth-line' in tail
        assert len(tail.splitlines()) <= 3
    finally:
        log.close()


def test_attach_output_and_wait_worker_ready(tmp_path: Path) -> None:
    path = tmp_path / 'worker.log'
    log = _harness.ProcessLog(path)
    log.open()
    proc = _harness.spawn_command(
        [
            sys.executable,
            '-u',
            '-c',
            "import time; print('boot', flush=True); print('durable worker', flush=True); time.sleep(0.2)",
        ],
        env=_test_env(),
    )
    thread = _harness.attach_output(proc, log)
    try:
        _harness.wait_worker_ready(proc, log=log, timeout=5.0)
        assert 'durable worker' in path.read_text(encoding='utf-8')
    finally:
        _harness.stop_process(proc)
        thread.join(timeout=2.0)
        log.close()


def test_wait_worker_ready_error_contains_log_path_and_tail(tmp_path: Path) -> None:
    path = tmp_path / 'worker.log'
    log = _harness.ProcessLog(path)
    log.open()
    proc = _harness.spawn_command(
        [sys.executable, '-u', '-c', "print('worker boom', flush=True); raise SystemExit(3)"],
        env=_test_env(),
    )
    thread = _harness.attach_output(proc, log)
    try:
        proc.wait(timeout=5)
        thread.join(timeout=2)
        with pytest.raises(AssertionError) as error:
            _harness.wait_worker_ready(proc, log=log, timeout=1.0)
        assert str(path) in str(error.value)
        assert 'worker boom' in str(error.value)
    finally:
        log.close()


def test_wait_http_ready_error_contains_log_path_and_tail(tmp_path: Path) -> None:
    path = tmp_path / 'server.log'
    log = _harness.ProcessLog(path)
    log.open()
    proc = _harness.spawn_command(
        [sys.executable, '-u', '-c', "print('server boom', flush=True); raise SystemExit(2)"],
        env=_test_env(),
    )
    thread = _harness.attach_output(proc, log)
    try:
        proc.wait(timeout=5)
        thread.join(timeout=2)
        with pytest.raises(AssertionError) as error:
            _harness.wait_http_ready(proc, log=log, url='http://127.0.0.1:1/', timeout=1.0)
        assert str(path) in str(error.value)
        assert 'server boom' in str(error.value)
    finally:
        log.close()


def test_wait_http_ready_timeout_reports_log_and_stops(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class _RefusingClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        def __enter__(self) -> _RefusingClient:
            return self

        def __exit__(self, *_args: object) -> bool:
            return False

        def get(self, _url: str) -> Any:
            raise _harness.httpx.HTTPError('offline')

    monkeypatch.setattr(_harness.httpx, 'Client', _RefusingClient)
    path = tmp_path / 'server.log'
    log = _harness.ProcessLog(path)
    log.open(header='server started')
    proc = _harness.spawn_command(
        [sys.executable, '-c', 'import time; time.sleep(30)'],
        env=_test_env(),
    )
    thread = _harness.attach_output(proc, log)
    try:
        with pytest.raises(AssertionError) as error:
            _harness.wait_http_ready(proc, log=log, url='http://127.0.0.1:1/', timeout=0.2)
        assert str(path) in str(error.value)
        assert 'server started' in str(error.value)
    finally:
        _harness.stop_process(proc)
        thread.join(timeout=2)
        log.close()


def test_ensure_ui_build_reuses_fresh_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    """Свежий manifest E2E переиспользуется без запуска сборки."""
    monkeypatch.setattr(_harness.prebuilt, 'is_prebuilt_fresh', lambda *_args, **_kwargs: True)
    monkeypatch.setattr(_harness.prebuilt, 'read_manifest', lambda _root: {'fingerprint': 'fresh'})
    monkeypatch.setattr(
        _harness,
        '_run_ui_build_once',
        lambda _log: pytest.fail('сборка не должна запускаться для свежего manifest'),
    )

    assert _harness.ensure_ui_build() is False


def test_ensure_ui_build_retries_prerender_econnreset_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Известный prerender ECONNRESET повторяется один раз с сохранением лога."""
    log_path = tmp_path / 'e2e-ui-build.log'
    builds: list[Path] = []
    monkeypatch.setattr(_harness, 'UI_BUILD_LOG_PATH', log_path)
    monkeypatch.setattr(
        _harness.prebuilt,
        'is_prebuilt_fresh',
        lambda _root, **kwargs: kwargs.get('respect_force') is False,
    )
    monkeypatch.setattr(_harness.prebuilt, 'read_manifest', lambda _root: {'fingerprint': 'fresh'})

    def _build(received: Path) -> int:
        builds.append(received)
        if len(builds) == 1:
            received.write_text('Prerender: Request failed for /: connect ECONNRESET\n', encoding='utf-8')
            return 1
        received.write_text('build ok\n', encoding='utf-8')
        return 0

    monkeypatch.setattr(_harness, '_run_ui_build_once', _build)

    assert _harness.ensure_ui_build() is True
    assert builds == [log_path, log_path]
    assert (tmp_path / 'e2e-ui-build.build-failure.log').exists()
    assert 'ECONNRESET' in capsys.readouterr().err


def test_ensure_ui_build_fails_without_retry_on_other_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Иная ошибка сборки E2E не маскируется повтором."""
    log_path = tmp_path / 'e2e-ui-build.log'
    calls: list[Path] = []
    monkeypatch.setattr(_harness, 'UI_BUILD_LOG_PATH', log_path)
    monkeypatch.setattr(_harness.prebuilt, 'is_prebuilt_fresh', lambda *_args, **_kwargs: False)

    def _build(received: Path) -> int:
        calls.append(received)
        received.write_text('Failed to build the frontend\n', encoding='utf-8')
        return 3

    monkeypatch.setattr(_harness, '_run_ui_build_once', _build)

    with pytest.raises(AssertionError, match='завершилась с кодом 3'):
        _harness.ensure_ui_build()

    assert calls == [log_path]


def test_ensure_ui_build_rejects_success_without_fresh_manifest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Успешный код сборки без актуального manifest — ошибка E2E-запуска."""
    log_path = tmp_path / 'e2e-ui-build.log'
    monkeypatch.setattr(_harness, 'UI_BUILD_LOG_PATH', log_path)
    monkeypatch.setattr(_harness.prebuilt, 'is_prebuilt_fresh', lambda *_args, **_kwargs: False)

    def _build(received: Path) -> int:
        received.write_text('build ok\n', encoding='utf-8')
        return 0

    monkeypatch.setattr(_harness, '_run_ui_build_once', _build)

    with pytest.raises(AssertionError, match='manifest'):
        _harness.ensure_ui_build()


def test_windows_tree_stop_uses_own_pid_not_port(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def _run(command: list[str], **_kwargs: Any) -> Any:
        calls.append(command)
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(_harness.subprocess, 'run', _run)
    _harness._windows_taskkill_tree(4242)

    assert calls
    command = calls[0]
    assert '/F' in command
    assert '/T' in command
    assert command[-2:] == ['/PID', '4242']
    assert str(_harness.DEFAULT_PORT) not in command


def test_posix_tree_stop_signals_group_even_when_parent_exited(monkeypatch: pytest.MonkeyPatch) -> None:
    signals: list[tuple[int, bool]] = []
    states = iter([True, False])

    class _ExitedProc:
        pid = 1234

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return 0

        def kill(self) -> None:
            pass

    monkeypatch.setattr(_harness, '_posix_group_alive', lambda _pgid: next(states))
    monkeypatch.setattr(
        _harness,
        '_signal_process_group',
        lambda pid, *, hard=False: signals.append((pid, hard)),
    )
    _harness._stop_posix_tree(_ExitedProc(), timeout=0.2)

    assert signals == [(1234, False)]


def test_stop_process_stops_real_child() -> None:
    proc = _harness.spawn_command(
        [sys.executable, '-c', 'import time; time.sleep(30)'],
        env=_test_env(),
    )
    started = time.monotonic()
    _harness.stop_process(proc)
    assert proc.poll() is not None
    assert time.monotonic() - started < 10.0


@pytest.mark.skipif(os.name == 'nt', reason='POSIX process group test')
def test_posix_stop_kills_orphan_child_after_parent_exit() -> None:
    code = (
        'import subprocess, sys\n'
        'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])\n'
        'print(child.pid, flush=True)\n'
    )
    proc = _harness.spawn_command([sys.executable, '-u', '-c', code], env=_test_env())
    assert proc.stdout is not None
    child_pid = int(proc.stdout.readline().strip())
    proc.wait(timeout=5)
    try:
        os.kill(child_pid, 0)
        _harness._stop_posix_tree(proc, timeout=5.0)
        deadline = time.monotonic() + 5.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        assert not alive
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(child_pid, 9)


def test_ensure_port_free_does_not_kill_listener() -> None:
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0))
    listener.listen(8)
    port = int(listener.getsockname()[1])
    try:
        with pytest.raises(_harness.PortBusyError) as error:
            _harness.ensure_port_free(port)
        assert str(port) in str(error.value)
        assert _harness.port_busy(port)
        assert _harness.wait_port_free(port, timeout=0.1) is False
    finally:
        listener.close()
    assert _harness.wait_port_free(port, timeout=1.0) is True


class _FakePage:
    def __init__(self) -> None:
        self.handlers: dict[str, list[Any]] = {}
        self.url = 'http://localhost:8913/chat/abc'
        self.title_text = 'Чат'
        self.title_error: Exception | None = None
        self.screenshot_error: Exception | None = None
        self.timeout: int | None = None

    def set_default_timeout(self, timeout: int) -> None:
        self.timeout = timeout

    def on(self, event: str, handler: Any) -> None:
        self.handlers.setdefault(event, []).append(handler)

    def title(self) -> str:
        if self.title_error is not None:
            raise self.title_error
        return self.title_text

    def screenshot(self, *, path: str, **_kwargs: Any) -> None:
        if self.screenshot_error is not None:
            raise self.screenshot_error
        Path(path).write_bytes(b'\x89PNG\r\n\x1a\n')

    def emit_console(self, text: str) -> None:
        for handler in self.handlers.get('console', []):
            handler(types.SimpleNamespace(type='error', text=text))

    def emit_pageerror(self, text: str) -> None:
        for handler in self.handlers.get('pageerror', []):
            handler(RuntimeError(text))


class _FakeContext:
    def __init__(self) -> None:
        self.pages: list[_FakePage] = []

    def new_page(self) -> _FakePage:
        page = _FakePage()
        self.pages.append(page)
        return page


class _FakeBrowser:
    def __init__(self) -> None:
        self.contexts: list[_FakeContext] = []
        self.closed = False

    def new_context(self) -> _FakeContext:
        context = _FakeContext()
        self.contexts.append(context)
        return context

    def close(self) -> None:
        self.closed = True


class _FakePlaywright:
    def __init__(self) -> None:
        self.chromium = types.SimpleNamespace(launch=self._launch)
        self.browsers: list[_FakeBrowser] = []

    def _launch(self) -> _FakeBrowser:
        browser = _FakeBrowser()
        self.browsers.append(browser)
        return browser


def test_open_page_success_cleans_only_own_failure_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failures = tmp_path / 'failures'
    monkeypatch.setattr(_harness, 'FAILURES_DIR', failures)
    nodeid = 'tests/e2e/test_x.py::test_success'
    own = failures / _harness.nodeid_slug(nodeid)
    own.mkdir(parents=True)
    (own / 'stale.png').write_bytes(b'old')
    sibling = failures / 'other-nodeid'
    sibling.mkdir()
    (sibling / 'keep.txt').write_text('keep', encoding='utf-8')
    playwright = _FakePlaywright()

    with _harness.open_page(playwright, nodeid=nodeid) as (_browser, _context, page, errors):
        assert page.timeout == _harness.DEFAULT_PAGE_TIMEOUT_MS
        assert errors == []

    assert not own.exists()
    assert (sibling / 'keep.txt').exists()
    assert playwright.browsers[0].closed


def test_open_page_failure_writes_screenshot_and_sanitized_meta(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failures = tmp_path / 'failures'
    monkeypatch.setattr(_harness, 'FAILURES_DIR', failures)
    nodeid = 'tests/e2e/test_x.py::test_failure'
    playwright = _FakePlaywright()
    slack_token = _fake_slack_token('123-secret')
    secret_error = ValueError(f'boom postgresql://user:secretpass@localhost:5432/db {slack_token}')

    def _raise_with_page() -> None:
        with _harness.open_page(playwright, nodeid=nodeid) as (_browser, _context, page, _errors):
            page.emit_console(slack_token)
            page.emit_pageerror('postgresql://user:secretpass@localhost:5432/db')
            raise secret_error

    with pytest.raises(ValueError, match='boom') as raised:
        _raise_with_page()

    assert raised.value is secret_error
    directory = failures / _harness.nodeid_slug(nodeid)
    meta_text = (directory / 'meta.json').read_text(encoding='utf-8')
    meta = json.loads(meta_text)
    assert meta['nodeid'] == nodeid
    assert meta['error']['type'] == 'ValueError'
    assert meta['url'] == 'http://localhost:8913/chat/abc'
    assert meta['title'] == 'Чат'
    assert meta['console_errors']
    assert meta['page_errors']
    assert 'secretpass' not in meta_text
    assert slack_token not in meta_text
    assert '<token>' in meta_text
    assert '<redacted>' in meta_text
    assert (directory / 'screenshot.png').read_bytes().startswith(b'\x89PNG')
    assert playwright.browsers[0].closed


def test_open_page_failure_before_close_survives_closed_page(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failures = tmp_path / 'failures'
    monkeypatch.setattr(_harness, 'FAILURES_DIR', failures)
    nodeid = 'tests/e2e/test_x.py::test_closed'
    playwright = _FakePlaywright()

    def _raise_with_closed_page() -> None:
        with _harness.open_page(playwright, nodeid=nodeid) as (_browser, _context, page, _errors):
            page.title_error = RuntimeError('Target page closed')
            page.screenshot_error = RuntimeError('Target page closed')
            raise AssertionError('original failure')

    with pytest.raises(AssertionError, match='original failure'):
        _raise_with_closed_page()

    directory = failures / _harness.nodeid_slug(nodeid)
    meta = json.loads((directory / 'meta.json').read_text(encoding='utf-8'))
    assert meta['error']['message'] == 'original failure'
    assert meta['title'] == ''
    assert meta['pages'][0]['screenshot'] is None
    assert not (directory / 'screenshot.png').exists()
    assert playwright.browsers[0].closed


def test_open_two_pages_failure_writes_both_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    failures = tmp_path / 'failures'
    monkeypatch.setattr(_harness, 'FAILURES_DIR', failures)
    nodeid = 'tests/e2e/test_x.py::test_two[param]'
    playwright = _FakePlaywright()

    token_b = _fake_slack_token('111-page-b')
    token_a = _fake_slack_token('222-page-a')

    def _raise_with_two_pages() -> None:
        with _harness.open_two_pages(playwright, nodeid=nodeid) as (
            _browser,
            page_b,
            page_a,
            errors_b,
            errors_a,
        ):
            page_b.emit_console(token_b)
            page_a.emit_pageerror(token_a)
            assert errors_b == [token_b]
            assert errors_a == [token_a]
            raise RuntimeError('two pages')

    with pytest.raises(RuntimeError, match='two pages'):
        _raise_with_two_pages()

    directory = failures / _harness.nodeid_slug(nodeid)
    meta = json.loads((directory / 'meta.json').read_text(encoding='utf-8'))
    assert len(meta['pages']) == 2
    assert meta['pages'][0]['screenshot'] == 'page-1.png'
    assert meta['pages'][1]['screenshot'] == 'page-2.png'
    assert (directory / 'page-1.png').exists()
    assert (directory / 'page-2.png').exists()
    assert token_b not in (directory / 'meta.json').read_text(encoding='utf-8')
    assert playwright.browsers[0].closed


def test_nodeid_slug_is_safe_and_stable() -> None:
    nodeid = 'tests/e2e/test_w3_hitl_ui.py::test_x[param/with:characters]'
    first = _harness.nodeid_slug(nodeid)
    second = _harness.nodeid_slug(nodeid)

    assert first == second
    assert '/' not in first
    assert ':' not in first
    assert '[' not in first
    assert len(_harness.nodeid_slug('x' * 500)) <= 130


def test_child_env_scrubs_db_and_sets_target(monkeypatch: pytest.MonkeyPatch) -> None:
    target = 'postgresql://target:target-secret@localhost:5432/sisyphus_e2e_42_abcdef123456'
    monkeypatch.setenv('SISYPHUS_E2E_DATABASE_URL', target)
    monkeypatch.setenv('SISYPHUS_E2E_ADMIN_URL', 'postgresql://admin:admin-secret@localhost:5432/postgres')
    monkeypatch.setenv('DATABASE_URL', 'postgresql://dev:dev-secret@localhost:5432/sisyphus_dev')
    monkeypatch.setenv('PERSISTENCE_DSN', 'postgresql://dev:dev-secret@localhost:5432/sisyphus_dev')
    monkeypatch.setenv('SISYPHUS_WORKER_LOCK_DSN', 'postgresql://dev:dev-secret@localhost:5432/sisyphus_dev')
    monkeypatch.setenv('SISYPHUS_E2E_SLOW_SECONDS', '9')

    env = _harness.child_env()

    assert env['DATABASE_URL'] == target
    assert env['PERSISTENCE_DSN'] == target
    assert env['SISYPHUS_WORKER_LOCK_DSN'] == target
    assert env['SISYPHUS_LISTEN_DSN'] == target
    assert env['SISYPHUS_E2E_DATABASE_URL'] == target
    assert env['SISYPHUS_E2E_ADMIN_URL'] == ''
    assert env['SISYPHUS_RUN_EXECUTION_MODE'] == 'worker'
    assert env['SISYPHUS_E2E_SLOW_SECONDS'] == '9'
    assert env['PYTHONIOENCODING'] == 'utf-8'
    serialized = '\n'.join(env.values())
    assert 'dev-secret' not in serialized
    assert 'admin-secret' not in serialized


def test_child_env_refuses_missing_or_dev_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv('SISYPHUS_E2E_DATABASE_URL', raising=False)
    monkeypatch.delenv('SISYPHUS_E2E_ADMIN_URL', raising=False)
    monkeypatch.setenv('DATABASE_URL', 'postgresql://dev:dev-secret@localhost:5432/sisyphus_dev')

    with pytest.raises(RuntimeError, match='SISYPHUS_E2E_DATABASE_URL'):
        _harness.child_env()

    monkeypatch.setenv(
        'SISYPHUS_E2E_DATABASE_URL',
        'postgresql://dev:dev-secret@localhost:5432/sisyphus_dev',
    )
    with pytest.raises(_harness.e2e_db.E2EDevDatabaseError):
        _harness.child_env()


def test_terminal_summary_lists_artifacts_and_log_tails(tmp_path: Path) -> None:
    assert _harness.format_terminal_summary(e2e_dir=tmp_path / 'missing', exitstatus=1) == []

    e2e_dir = tmp_path / 'ui_tests'
    e2e_dir.mkdir()
    assert _harness.format_terminal_summary(e2e_dir=e2e_dir, exitstatus=0) == [f'E2E artifacts: {e2e_dir}']

    (e2e_dir / 'e2e-server.log').write_text('server tail line\n', encoding='utf-8')
    (e2e_dir / 'e2e-worker.log').write_text('worker tail line\n', encoding='utf-8')
    failure = e2e_dir / 'failures' / 'node-slug'
    failure.mkdir(parents=True)
    (failure / 'meta.json').write_text('{}', encoding='utf-8')
    (failure / 'screenshot.png').write_bytes(b'png')

    lines = _harness.format_terminal_summary(e2e_dir=e2e_dir, exitstatus=0)
    text = '\n'.join(lines)
    assert str(e2e_dir) in text
    assert 'server tail line' in text
    assert 'worker tail line' in text
    assert 'failures/node-slug/meta.json' in text
    assert 'failures/node-slug/screenshot.png' in text
