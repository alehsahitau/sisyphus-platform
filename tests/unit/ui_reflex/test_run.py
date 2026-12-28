"""Тесты запуска Reflex UI: SelectorEventLoop для async psycopg на Windows."""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from src.infrastructure.runtime import RecoveringSelectorEventLoop
from src.ui_reflex import run as run_module
from src.ui_reflex.run import LOOP_FACTORY
from src.ui_reflex.runtime import prebuilt
from src.ui_reflex.runtime.framework_config import DEFAULT_BACKEND_PORT, parse_origins
from src.ui_reflex.runtime.loop import selector_loop_factory

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _restore_process_env() -> Iterator[None]:
    """Вернуть `os.environ` после тестов CLI/env-контракта."""
    snapshot = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(snapshot)


def test_selector_loop_factory_returns_selector_loop() -> None:
    """Фабрика Uvicorn отдаёт SelectorEventLoop (не Proactor)."""
    loop = selector_loop_factory()
    try:
        assert isinstance(loop, asyncio.SelectorEventLoop)
        if sys.platform == 'win32':
            assert isinstance(loop, RecoveringSelectorEventLoop)
    finally:
        loop.close()


def test_selector_loop_factory_recovers_self_pipe_on_windows() -> None:
    """На Windows Uvicorn-цикл пересоздаёт self-pipe после EOF."""
    loop = selector_loop_factory()
    try:
        if sys.platform != 'win32':
            assert not isinstance(loop, RecoveringSelectorEventLoop)
            return
        recovering = cast('RecoveringSelectorEventLoop', loop)
        peer = recovering._csock
        assert peer is not None
        peer.close()
        recovering.call_later(0.05, recovering.stop)
        recovering.run_forever()
        assert recovering.self_pipe_recoveries == 1
    finally:
        loop.close()


def test_loop_factory_path_is_importable() -> None:
    """`UVICORN_LOOP` указывает на модуль/функцию, а не на встроенный alias."""
    module_path, _, attribute = LOOP_FACTORY.partition(':')

    assert module_path == 'src.ui_reflex.runtime.loop'
    assert attribute == 'selector_loop_factory'


def test_ui_security_defaults_are_local_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """По умолчанию UI слушает loopback, CORS не wildcard, auto-setters выключены."""
    from src.infrastructure.config import env as env_module  # noqa: PLC0415 - патчится до импорта rxconfig

    monkeypatch.setattr(env_module, 'load_env_file', lambda: ())
    monkeypatch.delenv('SISYPHUS_BACKEND_HOST', raising=False)
    monkeypatch.delenv('SISYPHUS_CORS_ALLOWED_ORIGINS', raising=False)
    try:
        import rxconfig  # noqa: PLC0415 - модуль конфигурации Reflex читается на импорте

        config = importlib.reload(rxconfig).config

        assert config.backend_host == '127.0.0.1'
        assert config.cors_allowed_origins
        assert '*' not in config.cors_allowed_origins
        assert config.state_auto_setters is False
    finally:
        # Не оставляем в `sys.modules` конфиг, собранный под тестовым env.
        importlib.reload(rxconfig)


def test_cors_env_rejects_wildcard() -> None:
    """`*` в CORS-allowlist запрещён: периметр должен быть явным."""
    with pytest.raises(ValueError, match='wildcard'):
        parse_origins('*', source='SISYPHUS_CORS_ALLOWED_ORIGINS')


def test_cors_env_deduplicates_and_requires_http() -> None:
    """Allowlist чистит дубли и не принимает не-HTTP origin'ы."""
    assert parse_origins('https://a.example, https://a.example/', source='X') == ['https://a.example']
    with pytest.raises(ValueError, match='http'):
        parse_origins('file:///etc/passwd', source='X')


def _fake_config() -> SimpleNamespace:
    return SimpleNamespace(
        backend_host='127.0.0.1',
        loglevel=SimpleNamespace(subprocess_level=lambda: SimpleNamespace(value='warning')),
    )


def test_default_cli_keeps_legacy_reflex_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без флагов `run.py` запускает прежний `reflex run --env prod`."""
    calls: list[tuple[list[str], dict[str, str]]] = []

    def _call(command: list[str], *, env: dict[str, str]) -> int:
        calls.append((command, env))
        return 7

    monkeypatch.setattr(run_module.subprocess, 'call', _call)

    assert run_module.main([]) == 7
    command, env = calls[0]
    assert command == [sys.executable, '-m', 'reflex', 'run', '--env', 'prod']
    assert env['REFLEX_USE_GRANIAN'] == 'false'
    assert env['UVICORN_LOOP'] == LOOP_FACTORY


def test_build_only_uses_run_context_and_writes_manifest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`--build-only`: compile + setup_frontend_prod в run-context, затем manifest."""
    events: list[Any] = []
    monkeypatch.setattr(run_module, '_ensure_web_directory', lambda: events.append('web'))

    def _build(root: Path) -> None:
        events.append(('build', root))
        # Имитация dotenv-загрузки при импорте rxconfig: env после сборки не
        # должен расходиться с снимком, из которого посчитан manifest.
        os.environ['SISYPHUS_UI_THEME__DEFAULT_COLOR_MODE'] = 'dark'

    monkeypatch.setattr(run_module, '_compile_and_build_frontend', _build)
    index = tmp_path / '.web/build/client/index.html'
    index.parent.mkdir(parents=True)
    index.write_text('<html></html>', encoding='utf-8')

    assert run_module.build_only(tmp_path) == 0

    assert events == ['web', ('build', tmp_path)]
    assert os.environ['__REFLEX_COMPILE_CONTEXT'] == 'run'
    assert os.environ['REFLEX_ENV_MODE'] == 'prod'
    assert os.environ['REFLEX_BACKEND_PORT'] == str(DEFAULT_BACKEND_PORT)
    assert os.environ['REFLEX_FRONTEND_PORT'] == str(DEFAULT_BACKEND_PORT)
    manifest = prebuilt.read_manifest(tmp_path)
    assert manifest is not None
    assert manifest['fingerprint'] != prebuilt.build_fingerprint(tmp_path, environ=os.environ)
    without_dotenv = {key: value for key, value in os.environ.items() if key != 'SISYPHUS_UI_THEME__DEFAULT_COLOR_MODE'}
    assert manifest['fingerprint'] == prebuilt.build_fingerprint(tmp_path, environ=without_dotenv)
    assert prebuilt.is_prebuilt_fresh(tmp_path, environ=without_dotenv)


def test_build_only_calls_compile_then_setup_frontend_prod(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """`--build-only` выполняет ровно `_compile_app()` + `setup_frontend_prod(Path.cwd())`."""
    events: list[Any] = []
    monkeypatch.setattr(run_module, '_ensure_web_directory', lambda: None)
    monkeypatch.setattr(
        run_module,
        '_import_reflex_build',
        lambda: (
            lambda: events.append('compile'),
            SimpleNamespace(setup_frontend_prod=lambda root: events.append(('build', root))),
        ),
    )
    monkeypatch.setattr(run_module, 'Path', SimpleNamespace(cwd=lambda: tmp_path))

    assert run_module.build_only() == 0

    assert events == ['compile', ('build', tmp_path)]


def test_build_only_failure_removes_stale_manifest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка сборки даёт ненулевой код, лог и не оставляет прежний manifest."""
    prebuilt.write_manifest(tmp_path, fingerprint='old', reflex_version='0.12.1')
    monkeypatch.setattr(run_module, '_ensure_web_directory', lambda: None)

    def _fail(_root: Path) -> None:
        raise SystemExit(1)

    monkeypatch.setattr(run_module, '_compile_and_build_frontend', _fail)
    with caplog.at_level(logging.ERROR, logger='src.ui_reflex.run'):
        code = run_module.build_only(tmp_path)

    assert code == 1
    assert not prebuilt.manifest_path(tmp_path).exists()
    assert any(record.code == 1 for record in caplog.records if hasattr(record, 'code'))


def test_build_only_unexpected_error_returns_one_with_log(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Неожиданное исключение сборки логируется и возвращает код 1."""
    monkeypatch.setattr(run_module, '_ensure_web_directory', lambda: None)

    def _fail(_root: Path) -> None:
        raise RuntimeError('boom')

    monkeypatch.setattr(run_module, '_compile_and_build_frontend', _fail)
    with caplog.at_level(logging.ERROR, logger='src.ui_reflex.run'):
        code = run_module.build_only(tmp_path)

    assert code == 1
    assert any(record.error_type == 'RuntimeError' for record in caplog.records if hasattr(record, 'error_type'))


def test_main_dispatches_build_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """CLI `--build-only` вызывает сборку и возвращает её код."""
    monkeypatch.setattr(run_module, 'build_only', lambda: 4)

    assert run_module.main(['--build-only']) == 4


def test_prebuilt_fresh_runs_uvicorn_factory_in_process(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`--prebuilt` со свежей сборкой выставляет env и запускает Uvicorn-фабрику."""
    secret_calls: list[str] = []
    uvicorn_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(run_module.prebuilt, 'is_prebuilt_fresh', lambda *_args, **_kwargs: True)
    monkeypatch.setattr(run_module.prebuilt, 'read_manifest', lambda _root: {'fingerprint': 'fresh'})
    monkeypatch.setattr(
        run_module,
        '_run_build_subprocess',
        lambda _root: pytest.fail('fallback-сборка не должна запускаться для свежей сборки'),
    )
    monkeypatch.setattr(
        run_module,
        '_load_reflex_runtime',
        lambda: (
            _fake_config,
            lambda: secret_calls.append('key') or 'key',
        ),
    )
    monkeypatch.setattr(run_module, '_run_uvicorn', lambda **kwargs: uvicorn_calls.append(kwargs))

    with caplog.at_level(logging.INFO, logger='src.ui_reflex.run'):
        code = run_module.main(['--prebuilt'])

    assert code == 0
    assert secret_calls == ['key']
    assert uvicorn_calls == [
        {
            'app': 'reflex.utils.exec:_backend_app',
            'factory': True,
            'host': '127.0.0.1',
            'port': DEFAULT_BACKEND_PORT,
            'loop': LOOP_FACTORY,
            'log_level': 'warning',
        }
    ]
    assert os.environ['__REFLEX_SKIP_COMPILE'] == 'true'
    assert os.environ['__REFLEX_MOUNT_FRONTEND_COMPILED_APP'] == 'true'
    assert os.environ['__REFLEX_COMPILE_CONTEXT'] == 'run'
    assert os.environ['REFLEX_ENV_MODE'] == 'prod'
    assert os.environ['REFLEX_FRONTEND_PORT'] == str(DEFAULT_BACKEND_PORT)
    assert os.environ['REFLEX_BACKEND_PORT'] == str(DEFAULT_BACKEND_PORT)
    assert os.environ['REFLEX_USE_GRANIAN'] == 'false'


def test_prebuilt_stale_builds_once_then_serves(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Устаревшая сборка запускает ровно одну полную сборку и затем сервер."""
    fresh_calls: list[dict[str, Any]] = []
    build_calls: list[Path] = []

    def _fresh(_root: Path, **kwargs: Any) -> bool:
        fresh_calls.append(kwargs)
        return len(fresh_calls) >= 2

    monkeypatch.setattr(run_module.prebuilt, 'is_prebuilt_fresh', _fresh)
    monkeypatch.setattr(run_module.prebuilt, 'read_manifest', lambda _root: {'fingerprint': 'fresh'})
    monkeypatch.setattr(run_module, '_run_build_subprocess', lambda root: build_calls.append(root) or 0)
    monkeypatch.setattr(run_module, '_serve_prebuilt', lambda: 0)

    with caplog.at_level(logging.WARNING, logger='src.ui_reflex.run'):
        code = run_module.prebuilt_run(tmp_path)

    assert code == 0
    assert build_calls == [tmp_path]
    assert len(fresh_calls) == 2
    assert fresh_calls[1]['respect_force'] is False
    assert 'устарела' in caplog.text


def test_prebuilt_fallback_build_failure_returns_code(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Сбой fallback-сборки возвращает её код и не стартует сервер."""
    monkeypatch.setattr(run_module.prebuilt, 'is_prebuilt_fresh', lambda *_args, **_kwargs: False)
    monkeypatch.setattr(run_module, '_run_build_subprocess', lambda _root: 3)
    monkeypatch.setattr(run_module, '_serve_prebuilt', lambda: pytest.fail('сервер не должен стартовать'))

    assert run_module.prebuilt_run(tmp_path) == 3


def test_prebuilt_post_build_stale_refuses_to_serve(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Если после сборки manifest всё ещё не совпадает, сервер не стартует."""
    monkeypatch.setattr(run_module.prebuilt, 'is_prebuilt_fresh', lambda *_args, **_kwargs: False)
    monkeypatch.setattr(run_module, '_run_build_subprocess', lambda _root: 0)
    monkeypatch.setattr(run_module, '_serve_prebuilt', lambda: pytest.fail('устаревшая сборка не должна стартовать'))

    assert run_module.prebuilt_run(tmp_path) == 2


def test_prebuilt_secret_key_error_returns_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """Некорректный `REFLEX_SECRET_KEY` даёт понятную ошибку до старта сервера."""

    def _bad_secret() -> str:
        raise ValueError('short key')

    monkeypatch.setattr(run_module, '_load_reflex_runtime', lambda: (_fake_config, _bad_secret))
    monkeypatch.setattr(run_module, '_run_uvicorn', lambda **_kwargs: pytest.fail('сервер не должен стартовать'))

    assert run_module._serve_prebuilt() == 1


def test_prebuilt_log_level_override_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """`SISYPHUS_UI_LOG_LEVEL` переопределяет уровень Uvicorn из конфига Reflex."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setenv('SISYPHUS_UI_LOG_LEVEL', 'debug')
    monkeypatch.setattr(run_module, '_load_reflex_runtime', lambda: (_fake_config, lambda: 'key'))
    monkeypatch.setattr(run_module, '_run_uvicorn', lambda **kwargs: calls.append(kwargs))

    assert run_module._serve_prebuilt() == 0
    assert calls[0]['log_level'] == 'debug'
    assert calls[0]['loop'] == LOOP_FACTORY


def test_prebuilt_log_level_invalid_override_falls_back(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Неизвестный `SISYPHUS_UI_LOG_LEVEL` не роняет старт и даёт предупреждение."""
    calls: list[dict[str, Any]] = []
    monkeypatch.setenv('SISYPHUS_UI_LOG_LEVEL', 'verbose')
    monkeypatch.setattr(run_module, '_load_reflex_runtime', lambda: (_fake_config, lambda: 'key'))
    monkeypatch.setattr(run_module, '_run_uvicorn', lambda **kwargs: calls.append(kwargs))

    with caplog.at_level(logging.WARNING, logger='src.ui_reflex.run'):
        assert run_module._serve_prebuilt() == 0
    assert calls[0]['log_level'] == 'warning'
    assert 'SISYPHUS_UI_LOG_LEVEL' in caplog.text
