"""Единая браузерная сессия: lock, флаги Playwright MCP и общий Chromium."""

from __future__ import annotations

import json
import os
import platform
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sisyphus_devtools import ui_session


def _patch_paths(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    lock = tmp_path / 'ui.lock'
    monkeypatch.setattr(ui_session, '_lock_path', lambda: lock)
    monkeypatch.setattr(ui_session, 'repo_root', lambda: tmp_path)
    return lock


def test_acquire_blocks_second_session(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_paths(monkeypatch, tmp_path)
    assert ui_session.acquire().status == 'ok'
    blocked = ui_session.acquire()
    assert (blocked.status, blocked.reason) == ('blocked', 'ui_session_active')
    assert ui_session.release().status == 'ok'


def test_release_does_not_touch_foreign_lock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lock = _patch_paths(monkeypatch, tmp_path)
    payload = {'pid': os.getpid() + 1, 'kind': 'mcp', 'started_at': datetime.now(tz=UTC).isoformat()}
    lock.write_text(json.dumps(payload), encoding='utf-8')
    monkeypatch.setattr(ui_session, '_pid_alive', lambda _pid: True)
    result = ui_session.release()
    assert (result.status, result.reason) == ('blocked', 'lock_owned_by_other')
    assert lock.exists()


def test_stale_lock_is_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lock = _patch_paths(monkeypatch, tmp_path)
    started = (datetime.now(tz=UTC) - timedelta(hours=7)).isoformat()
    lock.write_text(json.dumps({'pid': os.getpid(), 'started_at': started}), encoding='utf-8')
    assert ui_session.read_lock() is None
    assert ui_session.acquire().status == 'ok'


def test_corrupt_lock_is_replaced(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lock = _patch_paths(monkeypatch, tmp_path)
    lock.write_text('{not json', encoding='utf-8')
    assert ui_session.read_lock() is None
    assert ui_session.acquire().status == 'ok'
    assert lock.exists()


def test_release_removes_stale_lock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lock = _patch_paths(monkeypatch, tmp_path)
    lock.write_text(json.dumps({'pid': os.getpid(), 'started_at': 'broken'}), encoding='utf-8')
    result = ui_session.release()
    assert (result.status, result.reason) == ('ok', 'stale_lock_removed')
    assert not lock.exists()


def test_read_lock_rejects_invalid_pid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lock = _patch_paths(monkeypatch, tmp_path)
    lock.write_text(json.dumps({'pid': 'abc', 'started_at': datetime.now(tz=UTC).isoformat()}), encoding='utf-8')
    assert ui_session.read_lock() is None


def test_acquire_marks_heartbeat_lock(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """MCP-сессия помечает lock как продлеваемый: от этого зависит liveness."""
    lock = _patch_paths(monkeypatch, tmp_path)
    assert ui_session.acquire('mcp', heartbeat=True).status == 'ok'
    assert json.loads(lock.read_text(encoding='utf-8'))['heartbeat'] is True


def test_heartbeat_lock_without_updates_expires(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Мёртвый владелец без heartbeat освобождает браузер, даже если pid «жив»."""
    lock = _patch_paths(monkeypatch, tmp_path)
    payload = {
        'pid': os.getpid(),
        'kind': 'mcp',
        'started_at': datetime.now(tz=UTC).isoformat(),
        'heartbeat': True,
    }
    lock.write_text(json.dumps(payload), encoding='utf-8')
    monkeypatch.setattr(ui_session, '_pid_alive', lambda _pid: True)
    stale = datetime.now(tz=UTC) - timedelta(seconds=ui_session.LOCK_HEARTBEAT_STALE_SECONDS + 5)
    os.utime(lock, (stale.timestamp(), stale.timestamp()))

    assert ui_session.read_lock() is None
    assert ui_session.acquire('mcp', heartbeat=True).status == 'ok'


def test_heartbeat_lock_blocks_while_fresh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Свежий heartbeat держит lock, второй владелец получает отказ."""
    lock = _patch_paths(monkeypatch, tmp_path)
    payload = {
        'pid': os.getpid(),
        'kind': 'mcp',
        'started_at': datetime.now(tz=UTC).isoformat(),
        'heartbeat': True,
    }
    lock.write_text(json.dumps(payload), encoding='utf-8')

    assert ui_session.read_lock() is not None
    assert ui_session.acquire('mcp').reason == 'ui_session_active'


def test_shared_chromium_prefers_expected_revision(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / 'ms-playwright'
    relative = _chromium_relative()
    for revision in (1194, 1248):
        binary = root / f'chromium-{revision}' / relative
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_bytes(b'')
    (root / 'chromium_headless_shell-1248').mkdir()
    monkeypatch.setattr(ui_session, '_browsers_root', lambda: root)
    monkeypatch.setattr(ui_session, '_expected_revision', lambda: 1194)
    assert ui_session.shared_chromium() == root / 'chromium-1194' / relative


def test_shared_chromium_falls_back_to_newest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / 'ms-playwright'
    relative = _chromium_relative()
    for revision in (1194, 1248):
        binary = root / f'chromium-{revision}' / relative
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_bytes(b'')
    monkeypatch.setattr(ui_session, '_browsers_root', lambda: root)
    monkeypatch.setattr(ui_session, '_expected_revision', lambda: 9999)
    assert ui_session.shared_chromium() == root / 'chromium-1248' / relative


def test_shared_chromium_returns_none_without_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(ui_session, '_browsers_root', lambda: tmp_path / 'absent')
    monkeypatch.setattr(ui_session, '_expected_revision', lambda: 1194)
    assert ui_session.shared_chromium() is None


def _chromium_relative() -> Path:
    relatives = (
        ui_session.WINDOWS_CHROMIUM
        if os.name == 'nt'
        else (ui_session.MAC_CHROMIUM if platform.system() == 'Darwin' else ui_session.LINUX_CHROMIUM)
    )
    return relatives[0]


def test_windows_pid_liveness() -> None:
    """kernel32-проверка не путает живой процесс с мёртвым."""
    if os.name != 'nt':
        pytest.skip('Windows API')
    assert ui_session._pid_alive(os.getpid()) is True
    assert ui_session._pid_alive(0) is False


def test_mcp_version_comes_from_package_json() -> None:
    """Версия Playwright MCP не дублируется в TOML: источник — package.json."""
    assert ui_session._pinned_version('@playwright/mcp') == '0.0.88'


def test_mcp_command_uses_pinned_package_and_shared_flags(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(ui_session, 'LOCAL_BIN', tmp_path / 'missing')
    monkeypatch.setattr(ui_session, 'shared_chromium', lambda: Path('/browsers/chrome'))
    monkeypatch.setattr(shutil, 'which', lambda name: '/usr/bin/bun' if 'bun' in name else None)
    config = {
        'mcp_package': '@playwright/mcp',
        'mcp_version': '0.0.88',
        'browser': 'chromium',
        'headless': True,
        'isolated': True,
        'viewport': '1280x720',
        'output_dir': 'logs/playwright',
        'share_browser': True,
    }
    command = ui_session.mcp_command(config)
    assert command[0] == '/usr/bin/bun'
    joined = ' '.join(command)
    assert '@playwright/mcp@0.0.88' in joined
    assert '--headless' in command
    assert '--isolated' in command
    assert '--viewport-size=1280x720' in command
    assert f'--executable-path={Path("/browsers/chrome")}' in command
    assert '--output-dir=' in joined
    assert '--browser=chromium' in command


def test_mcp_command_requires_runner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(ui_session, 'LOCAL_BIN', tmp_path / 'missing')
    monkeypatch.setattr(shutil, 'which', lambda _name: None)
    with pytest.raises(FileNotFoundError):
        ui_session.mcp_command({'output_dir': 'logs/playwright'})
