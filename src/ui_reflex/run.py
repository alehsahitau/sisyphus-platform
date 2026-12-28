"""Запуск Reflex UI: legacy prod, prebuilt-режим и полная сборка фронтенда.

По умолчанию сохраняется прежний путь `python -m reflex run --env prod` с
Uvicorn и SelectorEventLoop. `--build-only` выполняет полную prod-сборку
фронтенда и пишет manifest свежести, `--prebuilt` переиспользует свежую
сборку и поднимает Uvicorn (`reflex.utils.exec:_backend_app`) в этом процессе.
Уровень логов prebuilt-сервера переопределяется `SISYPHUS_UI_LOG_LEVEL`.
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.ui_reflex.runtime import prebuilt
from src.ui_reflex.runtime.framework_config import DEFAULT_BACKEND_PORT

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ['LOOP_FACTORY', 'build_only', 'main', 'prebuilt_run']

#: Путь к фабрике для `uvicorn --loop`.
LOOP_FACTORY = 'src.ui_reflex.runtime.loop:selector_loop_factory'

#: ASGI-фабрика backend'а Reflex в prod-режиме.
_BACKEND_FACTORY = 'reflex.utils.exec:_backend_app'

#: Допустимые уровни `SISYPHUS_UI_LOG_LEVEL` для Uvicorn.
_LOG_LEVELS = frozenset({'critical', 'error', 'warning', 'info', 'debug', 'trace'})

_log = logging.getLogger(__name__)


def _build_env() -> dict[str, str]:
    """Окружение run-context для prod-сборки и prebuilt-запуска."""
    env = prebuilt.context_env(DEFAULT_BACKEND_PORT)
    env['REFLEX_USE_GRANIAN'] = 'false'
    env['__REFLEX_COMPILE_CONTEXT'] = 'run'
    return env


def _prebuilt_env() -> dict[str, str]:
    """Окружение prebuilt-запуска: без компиляции и с монтированием `.web/build`."""
    env = _build_env()
    env['__REFLEX_SKIP_COMPILE'] = 'true'
    env['__REFLEX_MOUNT_FRONTEND_COMPILED_APP'] = 'true'
    return env


def _legacy_run() -> int:
    """Запустить прежний `reflex run --env prod` с SelectorEventLoop для backend'а."""
    env = {
        **os.environ,
        'REFLEX_USE_GRANIAN': 'false',
        'UVICORN_LOOP': LOOP_FACTORY,
    }
    return subprocess.call(
        [sys.executable, '-m', 'reflex', 'run', '--env', 'prod'],
        env=env,
    )


def _ensure_web_directory() -> None:
    """Подготовить `.web` как вход `reflex run`, если каталог отсутствует или устарел."""
    from reflex import reflex as reflex_cli  # noqa: PLC0415 - Reflex импортируется после установки env сборки
    from reflex.utils import prerequisites  # noqa: PLC0415 - Reflex импортируется после установки env сборки

    if not prerequisites.needs_reinit():
        return
    from reflex_base.config import get_config  # noqa: PLC0415 - Reflex импортируется после установки env сборки

    reflex_cli._init(name=get_config().app_name)


def _import_reflex_build() -> tuple[Any, Any]:
    """Вернуть точки входа Reflex для компиляции и Vite-сборки."""
    from reflex.reflex import _compile_app  # noqa: PLC0415 - тяжёлый импорт Reflex только в сборке
    from reflex.utils import build  # noqa: PLC0415 - тяжёлый импорт Reflex только в сборке

    return _compile_app, build


def _compile_and_build_frontend(root: Path) -> None:
    """Скомпилировать приложение Reflex и собрать prod-бандл Vite."""
    compile_app, build = _import_reflex_build()
    compile_app()
    build.setup_frontend_prod(root)


def build_only(root: Path | None = None) -> int:
    """Полная prod-сборка фронтенда и manifest свежести.

    Args:
        root: Корень проекта; по умолчанию текущий рабочий каталог.

    Returns:
        Код выхода процесса.
    """
    workspace = Path.cwd() if root is None else root
    build_env = _build_env()
    os.environ.update(build_env)
    with prebuilt.build_lock(workspace):
        # Manifest удаляется до сборки: прерванная сборка не должна выглядеть свежей.
        prebuilt.remove_manifest(workspace)
        try:
            _ensure_web_directory()
            _compile_and_build_frontend(workspace)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) and exc.code != 0 else 1
            _log.error('сборка UI завершилась с кодом %s', code, extra={'code': code})
            return code
        except Exception as exc:  # noqa: BLE001 - CLI обязан вернуть код, а не traceback
            _log.error(
                'сборка UI упала',
                extra={'error_type': type(exc).__name__},
            )
            return 1
        version = prebuilt.installed_reflex_version()
        fingerprint = prebuilt.build_fingerprint(workspace, environ=build_env, reflex_version=version)
        prebuilt.write_manifest(workspace, fingerprint=fingerprint, reflex_version=version)
    _log.info('сборка UI готова')
    return 0


def _run_build_subprocess(workspace: Path) -> int:
    """Выполнить `--build-only` отдельным процессом, сохранив его логи в поток."""
    completed = subprocess.run(
        [sys.executable, '-m', 'src.ui_reflex.run', '--build-only'],
        cwd=workspace,
        check=False,
    )
    return completed.returncode


def _load_reflex_runtime() -> tuple[Any, Any]:
    """Вернуть `get_config` и `ensure_secret_key` Reflex для prebuilt-запуска."""
    from reflex_base.config import get_config  # noqa: PLC0415 - Reflex импортируется после установки env запуска
    from reflex_base.session import ensure_secret_key  # noqa: PLC0415 - Reflex импортируется после установки env запуска

    return get_config, ensure_secret_key


def _run_uvicorn(**kwargs: Any) -> None:
    """Запустить Uvicorn в текущем процессе с переданными параметрами."""
    import uvicorn  # noqa: PLC0415 - uvicorn импортируется в момент запуска сервера

    uvicorn.run(**kwargs)


def _configured_log_level(config: Any) -> str:
    """Уровень логов Uvicorn из `SISYPHUS_UI_LOG_LEVEL` либо из конфига Reflex."""
    override = os.getenv('SISYPHUS_UI_LOG_LEVEL', '').strip().lower()
    if override in _LOG_LEVELS:
        return override
    if override:
        _log.warning('неизвестный SISYPHUS_UI_LOG_LEVEL, беру уровень из конфига Reflex')
    return str(config.loglevel.subprocess_level().value)


def _serve_prebuilt() -> int:
    """Поднять Uvicorn поверх уже проверенной prebuilt-сборки."""
    os.environ.update(_prebuilt_env())
    get_config, ensure_secret_key = _load_reflex_runtime()
    try:
        ensure_secret_key()
    except ValueError as exc:
        _log.error('секрет Reflex не задан корректно', extra={'error_type': type(exc).__name__})
        return 1
    try:
        config = get_config()
    except Exception as exc:  # noqa: BLE001 - конфиг недоступен: ошибка до старта сервера
        _log.error('конфигурация Reflex не загружена', extra={'error_type': type(exc).__name__})
        return 1
    log_level = _configured_log_level(config)
    _log.info('UI запущен в prebuilt-режиме', extra={'port': DEFAULT_BACKEND_PORT})
    _run_uvicorn(
        app=_BACKEND_FACTORY,
        factory=True,
        host=config.backend_host,
        port=DEFAULT_BACKEND_PORT,
        loop=LOOP_FACTORY,
        log_level=log_level,
    )
    return 0


def prebuilt_run(root: Path | None = None) -> int:
    """Запустить UI в prebuilt-режиме с fallback на полную сборку.

    Args:
        root: Корень проекта; по умолчанию текущий рабочий каталог.

    Returns:
        Код выхода процесса.
    """
    workspace = Path.cwd() if root is None else root
    env_updates = _prebuilt_env()
    try:
        prebuilt.ensure_build(
            workspace,
            runner=lambda _log_path: _run_build_subprocess(workspace),
            environ=env_updates,
            retry_prerender_econnreset=False,
            on_attempt=lambda _log_path: _log.warning(
                'prebuilt-сборка отсутствует или устарела, выполняю полную prod-сборку'
            ),
        )
    except prebuilt.PrebuiltBuildError as exc:
        if exc.reason == 'build_failed':
            _log.error('полная prod-сборка UI не выполнена', extra={'code': exc.returncode})
            return exc.returncode or 1
        _log.error('manifest сборки UI не соответствует входам после сборки')
        return 2
    os.environ.update(env_updates)
    return _serve_prebuilt()


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Разобрать аргументы CLI."""
    parser = argparse.ArgumentParser(description='Запуск Reflex UI Sisyphus.')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--build-only', action='store_true', help='собрать prod-фронтенд и записать manifest')
    mode.add_argument('--prebuilt', action='store_true', help='запустить UI из свежей prod-сборки')
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Точка входа: legacy `reflex run`, `--build-only` или `--prebuilt`."""
    args = _parse_args(argv)
    if args.build_only:
        return build_only()
    if args.prebuilt:
        return prebuilt_run()
    return _legacy_run()


if __name__ == '__main__':  # pragma: no cover - запуск процесса
    raise SystemExit(main())
