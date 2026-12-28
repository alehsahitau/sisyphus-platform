"""Тесты manifest свежести prebuilt-фронтенда Reflex UI."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from src.ui_reflex.runtime import prebuilt

_VERSION = '0.12.1'

_BASE_FILES = {
    'src/ui_reflex/app.py': 'app = 1\n',
    'src/ui_reflex/runtime/run.py': 'run = 1\n',
    'assets/app.js': 'console.log(1);\n',
    'rxconfig.py': 'config = {}\n',
    'config/ui.toml': 'max = 1\n',
    'config/i18n/ru.toml': 'hello = "привет"\n',
    'config/i18n/en.toml': 'hello = "hi"\n',
    'src/infrastructure/config/ui.py': 'ui = 1\n',
    'pyproject.toml': 'reflex==0.12.1\n',
    'uv.lock': 'version = 1\n',
    'reflex.lock/package.json': '{"name":"reflex"}\n',
    'reflex.lock/bun.lock': 'bun lock\n',
    'src/application/service.py': 'backend = 1\n',
    'tests/unit/test_x.py': 'test = 1\n',
    'docs/note.md': 'doc\n',
    '.web/build/client/index.html': '<html></html>\n',
}


def _write_repo(root: Path, overrides: dict[str, str] | None = None) -> None:
    files = {**_BASE_FILES, **(overrides or {})}
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding='utf-8', newline='\n')


def _env(**overrides: str) -> dict[str, str]:
    env = prebuilt.context_env(8913, environ={})
    env.update(overrides)
    return env


def _seed_manifest(root: Path, *, env: dict[str, str] | None = None, version: str = _VERSION) -> str:
    effective_env = _env() if env is None else env
    fingerprint = prebuilt.build_fingerprint(root, environ=effective_env, reflex_version=version)
    prebuilt.write_manifest(
        root, fingerprint=fingerprint, reflex_version=version, created_at='2026-12-27T00:00:00+00:00'
    )
    return fingerprint


def test_fresh_prebuilt_reuses_build(tmp_path: Path) -> None:
    """Свежий manifest и существующий бандл дают reuse."""
    _write_repo(tmp_path)
    _seed_manifest(tmp_path)

    assert prebuilt.is_prebuilt_fresh(tmp_path, environ=_env(), reflex_version=_VERSION)


def test_missing_build_or_manifest_is_stale(tmp_path: Path) -> None:
    """Нет index.html или manifest — сборка не свежая."""
    _write_repo(tmp_path)
    _seed_manifest(tmp_path)
    (tmp_path / '.web/build/client/index.html').unlink()

    assert not prebuilt.is_prebuilt_fresh(tmp_path, environ=_env(), reflex_version=_VERSION)

    _write_repo(tmp_path)
    prebuilt.remove_manifest(tmp_path)
    assert not prebuilt.is_prebuilt_fresh(tmp_path, environ=_env(), reflex_version=_VERSION)


def test_invalid_utf8_manifest_is_stale(tmp_path: Path) -> None:
    """Невалидный UTF-8 manifest не роняет проверку: он читается как отсутствующий."""
    _write_repo(tmp_path)
    _seed_manifest(tmp_path)
    prebuilt.manifest_path(tmp_path).write_bytes(b'\xff\xfe\x00broken')

    assert prebuilt.read_manifest(tmp_path) is None
    assert not prebuilt.is_prebuilt_fresh(tmp_path, environ=_env(), reflex_version=_VERSION)


def test_corrupt_or_foreign_manifest_is_stale(tmp_path: Path) -> None:
    """Битый JSON, чужая версия схемы и другая версия Reflex не переиспользуются."""
    _write_repo(tmp_path)
    _seed_manifest(tmp_path)
    manifest = prebuilt.manifest_path(tmp_path)

    manifest.write_text('{not json', encoding='utf-8')
    assert prebuilt.read_manifest(tmp_path) is None
    assert not prebuilt.is_prebuilt_fresh(tmp_path, environ=_env(), reflex_version=_VERSION)

    manifest.write_text(json.dumps([1, 2, 3]), encoding='utf-8')
    assert prebuilt.read_manifest(tmp_path) is None

    _seed_manifest(tmp_path)
    data = json.loads(manifest.read_text(encoding='utf-8'))
    data['version'] = prebuilt.MANIFEST_VERSION + 1
    manifest.write_text(json.dumps(data), encoding='utf-8')
    assert not prebuilt.is_prebuilt_fresh(tmp_path, environ=_env(), reflex_version=_VERSION)

    _seed_manifest(tmp_path)
    assert not prebuilt.is_prebuilt_fresh(tmp_path, environ=_env(), reflex_version='0.12.2')


@pytest.mark.parametrize(
    'relative',
    [
        'src/ui_reflex/app.py',
        'src/ui_reflex/runtime/run.py',
        'assets/app.js',
        'rxconfig.py',
        'config/ui.toml',
        'config/i18n/ru.toml',
        'config/i18n/en.toml',
        'src/infrastructure/config/ui.py',
        'pyproject.toml',
        'uv.lock',
        'reflex.lock/package.json',
        'reflex.lock/bun.lock',
    ],
)
def test_frontend_input_change_invalidates_build(tmp_path: Path, relative: str) -> None:
    """Изменение любого явного frontend-входа требует пересборки."""
    _write_repo(tmp_path)
    _seed_manifest(tmp_path)
    target = tmp_path / relative
    target.write_text(target.read_text(encoding='utf-8') + '# changed\n', encoding='utf-8')

    assert not prebuilt.is_prebuilt_fresh(tmp_path, environ=_env(), reflex_version=_VERSION)


def test_new_and_removed_frontend_file_invalidates_build(tmp_path: Path) -> None:
    """Появление и удаление файла в отслеживаемых каталогах ловится fingerprint'ом."""
    _write_repo(tmp_path)
    _seed_manifest(tmp_path)
    added = tmp_path / 'src/ui_reflex/runtime/new_module.py'
    added.write_text('x = 1\n', encoding='utf-8')
    assert not prebuilt.is_prebuilt_fresh(tmp_path, environ=_env(), reflex_version=_VERSION)

    added.unlink()
    _seed_manifest(tmp_path)
    (tmp_path / 'assets/removed.js').write_text('y', encoding='utf-8')
    _seed_manifest(tmp_path)
    (tmp_path / 'assets/app.js').unlink()
    assert not prebuilt.is_prebuilt_fresh(tmp_path, environ=_env(), reflex_version=_VERSION)


def test_mtime_only_change_reuses_build(tmp_path: Path) -> None:
    """Смена mtime без изменения содержимого не инвалидирует сборку."""
    _write_repo(tmp_path)
    _seed_manifest(tmp_path)
    target = tmp_path / 'src/ui_reflex/app.py'
    os.utime(target, (946684800.0, 946684800.0))

    assert prebuilt.is_prebuilt_fresh(tmp_path, environ=_env(), reflex_version=_VERSION)


def test_backend_only_changes_do_not_invalidate_build(tmp_path: Path) -> None:
    """Backend-код, тесты и docs не входят в fingerprint фронтенда."""
    _write_repo(tmp_path)
    _seed_manifest(tmp_path)
    (tmp_path / 'src/application/service.py').write_text('backend = 2\n', encoding='utf-8')
    (tmp_path / 'tests/unit/test_x.py').write_text('test = 2\n', encoding='utf-8')
    (tmp_path / 'docs/note.md').write_text('doc 2\n', encoding='utf-8')
    (tmp_path / 'src/ui_reflex/__pycache__').mkdir()
    (tmp_path / 'src/ui_reflex/__pycache__/app.pyc').write_bytes(b'\x00\x01')

    assert prebuilt.is_prebuilt_fresh(tmp_path, environ=_env(), reflex_version=_VERSION)


@pytest.mark.parametrize(
    'overrides',
    [
        {'REFLEX_BACKEND_PORT': '9000'},
        {'REFLEX_FRONTEND_PORT': '9000'},
        {'REFLEX_ENV_MODE': 'dev'},
        {'REFLEX_API_URL': 'https://api.example.test'},
        {'SISYPHUS_UI_THEME__DEFAULT_COLOR_MODE': 'dark'},
        {'SISYPHUS_I18N_DEFAULT_LOCALE': 'en'},
    ],
)
def test_build_env_change_invalidates_build(tmp_path: Path, overrides: dict[str, str]) -> None:
    """Build-влияющие env и порт ловятся fingerprint'ом окружения."""
    _write_repo(tmp_path)
    _seed_manifest(tmp_path)

    assert not prebuilt.is_prebuilt_fresh(tmp_path, environ=_env(**overrides), reflex_version=_VERSION)


def test_force_env_invalidates_freshness_but_not_fingerprint(tmp_path: Path) -> None:
    """Флаг force требует пересборку, но не становится частью fingerprint."""
    _write_repo(tmp_path)
    _seed_manifest(tmp_path, env=_env(SISYPHUS_UI_REBUILD='1'))

    assert prebuilt.is_prebuilt_fresh(tmp_path, environ=_env())
    for name in prebuilt.REBUILD_ENV_VARS:
        forced = _env(**{name: '1'})
        assert prebuilt.force_rebuild_requested(forced)
        assert not prebuilt.is_prebuilt_fresh(tmp_path, environ=forced, reflex_version=_VERSION)
        assert prebuilt.is_prebuilt_fresh(tmp_path, environ=forced, reflex_version=_VERSION, respect_force=False)
    assert not prebuilt.force_rebuild_requested(_env(SISYPHUS_UI_REBUILD='0', SISYPHUS_E2E_REBUILD=''))
    assert prebuilt.is_prebuilt_fresh(tmp_path, environ=_env(SISYPHUS_UI_REPLICAS='3'), reflex_version=_VERSION)


def test_ensure_build_reuses_fresh_manifest(tmp_path: Path) -> None:
    """Свежий manifest возвращается без запуска сборки."""
    _write_repo(tmp_path)
    _seed_manifest(tmp_path)
    events: list[str] = []

    result = prebuilt.ensure_build(
        tmp_path,
        runner=lambda _log: pytest.fail('сборка не должна запускаться для свежего manifest'),
        environ=_env(),
        on_reuse=lambda: events.append('reuse'),
    )

    manifest = prebuilt.read_manifest(tmp_path)
    assert manifest is not None
    assert result.built is False
    assert result.manifest == manifest
    assert result.log_path is None
    assert events == ['reuse']


def test_ensure_build_builds_stale_and_returns_verified_manifest(tmp_path: Path) -> None:
    """Устаревший manifest пересобирается один раз, итог проверяется по входам."""
    _write_repo(tmp_path)
    _seed_manifest(tmp_path)
    (tmp_path / 'src/ui_reflex/app.py').write_text('app = 2\n', encoding='utf-8')
    log_path = tmp_path / 'build.log'
    attempts: list[Path | None] = []
    attempts_callback: list[Path | None] = []

    def _runner(log_path_value: Path | None) -> int:
        attempts.append(log_path_value)
        _seed_manifest(tmp_path)
        return 0

    result = prebuilt.ensure_build(
        tmp_path,
        runner=_runner,
        environ=_env(),
        new_log_path=lambda: log_path,
        on_attempt=attempts_callback.append,
    )

    assert result.built is True
    assert result.log_path == log_path
    assert result.manifest == prebuilt.read_manifest(tmp_path)
    assert result.manifest['fingerprint'] == prebuilt.build_fingerprint(
        tmp_path, environ=_env(), reflex_version=_VERSION
    )
    assert attempts == [log_path]
    assert attempts_callback == [log_path]


def test_ensure_build_force_rebuilds_and_ignores_force_after_build(tmp_path: Path) -> None:
    """Force-флаг запускает сборку, но не мешает проверить её manifest."""
    _write_repo(tmp_path)
    env = _env(SISYPHUS_UI_REBUILD='1')
    _seed_manifest(tmp_path, env=env)
    log_path = tmp_path / 'forced.log'

    def _runner(_log_path: Path | None) -> int:
        _seed_manifest(tmp_path, env=env)
        return 0

    result = prebuilt.ensure_build(
        tmp_path,
        runner=_runner,
        environ=env,
        new_log_path=lambda: log_path,
    )

    assert result.built is True
    assert result.log_path == log_path


def test_ensure_build_retries_prerender_econnreset_once(tmp_path: Path) -> None:
    """Известный prerender ECONNRESET даёт один повтор с сохранением лога."""
    _write_repo(tmp_path)
    attempts: list[Path | None] = []
    retries: list[Path] = []
    log_paths = iter([tmp_path / 'attempt-1.log', tmp_path / 'attempt-2.log'])

    def _runner(log_path: Path | None) -> int:
        assert log_path is not None
        attempts.append(log_path)
        if len(attempts) == 1:
            log_path.write_text('Prerender: Request failed for /: connect ECONNRESET\n', encoding='utf-8')
            return 1
        log_path.write_text('build ok\n', encoding='utf-8')
        _seed_manifest(tmp_path)
        return 0

    result = prebuilt.ensure_build(
        tmp_path,
        runner=_runner,
        environ=_env(),
        new_log_path=lambda: next(log_paths),
        on_retry=retries.append,
    )

    failed_log = tmp_path / 'attempt-1.build-failure.log'
    assert result.built is True
    assert attempts == [tmp_path / 'attempt-1.log', tmp_path / 'attempt-2.log']
    assert failed_log.exists()
    assert retries == [failed_log]
    assert result.failed_log_path == failed_log
    assert result.log_path == attempts[1]


def test_ensure_build_does_not_retry_other_failure(tmp_path: Path) -> None:
    """Ошибка сборки без prerender ECONNRESET не повторяется."""
    _write_repo(tmp_path)
    log_path = tmp_path / 'build.log'
    attempts: list[Path | None] = []

    def _runner(log_path_value: Path | None) -> int:
        attempts.append(log_path_value)
        assert log_path_value is not None
        log_path_value.write_text('Failed to build the frontend\n', encoding='utf-8')
        return 2

    with pytest.raises(prebuilt.PrebuiltBuildError) as error:
        prebuilt.ensure_build(
            tmp_path,
            runner=_runner,
            environ=_env(),
            new_log_path=lambda: log_path,
        )

    assert error.value.reason == 'build_failed'
    assert error.value.returncode == 2
    assert error.value.log_path == log_path
    assert attempts == [log_path]


def test_ensure_build_stops_after_second_econnreset(tmp_path: Path) -> None:
    """Повторный prerender ECONNRESET не запускает бесконечную серию сборок."""
    _write_repo(tmp_path)
    attempts: list[Path | None] = []
    log_paths = iter([tmp_path / 'attempt-1.log', tmp_path / 'attempt-2.log'])

    def _runner(log_path: Path | None) -> int:
        assert log_path is not None
        attempts.append(log_path)
        log_path.write_text('Prerender: Request failed for /: connect ECONNRESET\n', encoding='utf-8')
        return 1

    with pytest.raises(prebuilt.PrebuiltBuildError) as error:
        prebuilt.ensure_build(
            tmp_path,
            runner=_runner,
            environ=_env(),
            new_log_path=lambda: next(log_paths),
        )

    assert error.value.reason == 'build_failed'
    assert error.value.returncode == 1
    assert attempts == [tmp_path / 'attempt-1.log', tmp_path / 'attempt-2.log']
    assert (tmp_path / 'attempt-1.build-failure.log').exists()
    assert error.value.failed_log_path == tmp_path / 'attempt-1.build-failure.log'
    assert error.value.log_path == tmp_path / 'attempt-2.log'


def test_ensure_build_rejects_success_without_fresh_manifest(tmp_path: Path) -> None:
    """Код 0 без актуального manifest — ошибка stale_manifest, а не успех."""
    _write_repo(tmp_path)
    _seed_manifest(tmp_path)
    (tmp_path / 'src/ui_reflex/app.py').write_text('app = 2\n', encoding='utf-8')
    log_path = tmp_path / 'build.log'
    log_path.write_text('build ok\n', encoding='utf-8')

    with pytest.raises(prebuilt.PrebuiltBuildError) as error:
        prebuilt.ensure_build(
            tmp_path,
            runner=lambda _log_path: 0,
            environ=_env(),
            new_log_path=lambda: log_path,
        )

    assert error.value.reason == 'stale_manifest'
    assert error.value.returncode == 0
    assert error.value.log_path == log_path


def test_is_prerender_econnreset_log_requires_both_markers(tmp_path: Path) -> None:
    """Известный флейк определяется по паре маркеров без падения на отсутствии файла."""
    path = tmp_path / 'build.log'
    path.write_text('Prerender: Request failed: ECONNRESET', encoding='utf-8')

    assert prebuilt.is_prerender_econnreset_log(path)
    path.write_text('Prerender: timeout', encoding='utf-8')
    assert not prebuilt.is_prerender_econnreset_log(path)
    assert not prebuilt.is_prerender_econnreset_log(tmp_path / 'missing.log')


def test_manifest_is_written_atomically_with_lf(tmp_path: Path) -> None:
    """Manifest — валидный JSON с LF и без временных файлов рядом."""
    _write_repo(tmp_path)
    prebuilt.write_manifest(
        tmp_path, fingerprint='a' * 64, reflex_version=_VERSION, created_at='2026-12-27T00:00:00+00:00'
    )
    prebuilt.write_manifest(
        tmp_path, fingerprint='b' * 64, reflex_version=_VERSION, created_at='2026-12-27T00:00:01+00:00'
    )

    raw = prebuilt.manifest_path(tmp_path).read_bytes()
    assert raw.endswith(b'\n')
    assert b'\r' not in raw
    payload = json.loads(raw.decode('utf-8'))
    assert payload == {
        'version': prebuilt.MANIFEST_VERSION,
        'fingerprint': 'b' * 64,
        'reflex_version': _VERSION,
        'created_at': '2026-12-27T00:00:01+00:00',
    }
    web_entries = {path.name for path in (tmp_path / '.web').iterdir()}
    assert not any(name.endswith('.tmp') for name in web_entries)


def test_build_lock_creates_sidecar_and_serializes_wait(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Lock создаёт sidecar, ждёт занятый lock и отпускает после выхода."""
    calls: list[int] = []

    def _acquire(fd: int) -> bool:
        del fd
        calls.append(1)
        return len(calls) >= 2

    monkeypatch.setattr(prebuilt, '_try_acquire_lock', _acquire)
    with prebuilt.build_lock(tmp_path, timeout=1.0):
        assert prebuilt.lock_path(tmp_path).is_file()

    assert len(calls) == 2


def test_build_lock_times_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Недоступный lock не висит бесконечно."""
    monkeypatch.setattr(prebuilt, '_try_acquire_lock', lambda _fd: False)

    with pytest.raises(TimeoutError, match='lock сборки UI'), prebuilt.build_lock(tmp_path, timeout=-1.0):
        pass


def test_build_lock_uses_real_file_lock(tmp_path: Path) -> None:
    """Реальный OS-lock берётся и освобождается повторно."""
    with prebuilt.build_lock(tmp_path):
        assert prebuilt.lock_path(tmp_path).is_file()
    with prebuilt.build_lock(tmp_path):
        assert prebuilt.lock_path(tmp_path).is_file()


def test_build_lock_blocks_second_process(tmp_path: Path) -> None:
    """Второй процесс не получает занятый lock и упирается в timeout."""
    import subprocess  # noqa: PLC0415 - тест проверяет межпроцессный lock
    import sys  # noqa: PLC0415 - тест проверяет межпроцессный lock

    repo_root = Path(__file__).resolve().parents[3]
    holder_code = (
        'import sys\n'
        'from pathlib import Path\n'
        'from src.ui_reflex.runtime import prebuilt\n'
        'with prebuilt.build_lock(Path(sys.argv[1])):\n'
        "    print('locked', flush=True)\n"
        '    sys.stdin.readline()\n'
    )
    probe_code = (
        'import sys\n'
        'from pathlib import Path\n'
        'from src.ui_reflex.runtime import prebuilt\n'
        'try:\n'
        '    with prebuilt.build_lock(Path(sys.argv[1]), timeout=0.2):\n'
        "        print('acquired')\n"
        'except TimeoutError:\n'
        "    print('timeout')\n"
    )
    holder = subprocess.Popen(  # noqa: S603 - команда фиксирована тестом
        [sys.executable, '-c', holder_code, str(tmp_path)],
        cwd=repo_root,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == 'locked'
        probe = subprocess.run(  # noqa: S603 - команда фиксирована тестом
            [sys.executable, '-c', probe_code, str(tmp_path)],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        assert probe.stdout.strip() == 'timeout', probe.stderr
    finally:
        if holder.stdin is not None:
            holder.stdin.close()
        holder.wait(timeout=15)
