"""Fast-путь `src.ui_reflex.run --prebuilt` для E2E и его окружение."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from src.ui_reflex import run

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def test_prebuilt_ready_requires_production_bundle(tmp_path: Path) -> None:
    assert run.prebuilt_ready(tmp_path) is False
    index = tmp_path / run.PREBUILT_INDEX
    index.parent.mkdir(parents=True)
    index.write_text('<html></html>', encoding='utf-8')
    assert run.prebuilt_ready(tmp_path) is True


def test_prebuilt_env_enables_skip_compile_and_mount(tmp_path: Path) -> None:
    env = run.prebuilt_env('127.0.0.1', 8913, base={'PATH': 'x', 'REFLEX_ENV_MODE': 'dev'})

    assert env['PATH'] == 'x'
    assert env['__REFLEX_SKIP_COMPILE'] == 'true'
    assert env['__REFLEX_MOUNT_FRONTEND_COMPILED_APP'] == 'true'
    assert env['__REFLEX_COMPILE_CONTEXT'] == 'run'
    assert env['REFLEX_ENV_MODE'] == 'prod'
    assert env['REFLEX_USE_GRANIAN'] == 'false'
    assert env['UVICORN_LOOP'] == run.LOOP_FACTORY
    assert env['REFLEX_FRONTEND_PORT'] == '8913'
    assert env['REFLEX_BACKEND_PORT'] == '8913'
    assert env['SISYPHUS_BACKEND_HOST'] == '127.0.0.1'


def test_prebuilt_command_runs_backend_factory_without_rebuild() -> None:
    command = run.prebuilt_command('127.0.0.1', 8913)

    assert command[:4] == [sys.executable, '-m', 'uvicorn', '--host']
    assert command[command.index('--port') + 1] == '8913'
    assert command[command.index('--factory') + 1] == 'reflex.utils.exec:_backend_app'
    assert 'reflex run' not in ' '.join(command)


def test_main_prebuilt_without_bundle_fails_fast(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run.main(['--prebuilt'], root=tmp_path) == 2
    assert '--prebuilt' in capsys.readouterr().err


def test_main_prebuilt_invokes_uvicorn_with_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    index = tmp_path / run.PREBUILT_INDEX
    index.parent.mkdir(parents=True)
    index.write_text('<html></html>', encoding='utf-8')
    captured: dict[str, object] = {}

    def _fake_call(argv: list[str], **kwargs: object) -> int:
        captured['argv'] = argv
        captured.update(kwargs)
        return 0

    monkeypatch.setattr(run.subprocess, 'call', _fake_call)

    assert run.main(['--prebuilt', '--port', '9001'], root=tmp_path) == 0
    assert captured['argv'] == run.prebuilt_command('127.0.0.1', 9001)
    assert captured['cwd'] == tmp_path
    env = captured['env']
    assert isinstance(env, dict)
    assert env['__REFLEX_SKIP_COMPILE'] == 'true'
    assert env['REFLEX_BACKEND_PORT'] == '9001'


def test_main_default_delegates_to_reflex_run_prod(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    def _fake_call(argv: list[str], **kwargs: object) -> int:
        captured['argv'] = argv
        captured.update(kwargs)
        return 3

    monkeypatch.setattr(run.subprocess, 'call', _fake_call)

    assert run.main([], root=tmp_path) == 3
    assert captured['argv'] == [sys.executable, '-m', 'reflex', 'run', '--env', 'prod']
    env = captured['env']
    assert isinstance(env, dict)
    assert env['REFLEX_USE_GRANIAN'] == 'false'
    assert env['UVICORN_LOOP'] == run.LOOP_FACTORY
