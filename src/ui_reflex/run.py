"""Запуск Reflex UI в prod-режиме с совместимым event loop.

`reflex run --env prod` по умолчанию использует Granian/Uvicorn, которые на Windows
создают `ProactorEventLoop`; psycopg async с ним не работает. Здесь:
    * принудительно выбирается Uvicorn (`REFLEX_USE_GRANIAN=false`);
    * задаётся кастомный loop factory (`UVICORN_LOOP`), который возвращает
      `SelectorEventLoop` для backend-процесса.

`UVICORN_LOOP` читается CLI Uvicorn (`auto_envvar_prefix="UVICORN"`), поэтому
дочерний `python -m uvicorn` получает тот же loop. Компиляция фронтенда идёт в
обычном процессе и не затрагивается.

Режим `--prebuilt` пропускает компиляцию и production-build: backend поднимается
напрямую через Uvicorn и монтирует уже собранный `.web/build/client`. Это нужно
для E2E-итераций после `reflex run`/`reflex compile`: старт занимает секунды
вместо холодной сборки фронтенда. Для `--prebuilt` нужен готовый
`.web/build/client/index.html`.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = [
    'DEFAULT_HOST',
    'DEFAULT_PORT',
    'LOOP_FACTORY',
    'PREBUILT_INDEX',
    'main',
    'prebuilt_command',
    'prebuilt_env',
    'prebuilt_ready',
]

#: Путь к фабрике для `uvicorn --loop`.
LOOP_FACTORY = 'src.ui_reflex.runtime.loop:selector_loop_factory'

#: Хост и порт prod-стенда по умолчанию (см. `DEFAULT_BACKEND_PORT`).
DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 8913

#: Готовый production-бандл, который монтирует `--prebuilt`.
PREBUILT_INDEX = Path('.web') / 'build' / 'client' / 'index.html'

#: Внутренние env-переменные Reflex 0.12: без компиляции и с монтированием бандла.
_PREBUILT_ENV = {
    '__REFLEX_SKIP_COMPILE': 'true',
    '__REFLEX_MOUNT_FRONTEND_COMPILED_APP': 'true',
    '__REFLEX_COMPILE_CONTEXT': 'run',
    'REFLEX_ENV_MODE': 'prod',
    'REFLEX_USE_GRANIAN': 'false',
    'UVICORN_LOOP': LOOP_FACTORY,
}


def prebuilt_ready(root: Path | None = None) -> bool:
    """Есть ли собранный production-бандл для `--prebuilt`."""
    base = (root or Path.cwd()).resolve()
    return (base / PREBUILT_INDEX).is_file()


def prebuilt_env(host: str, port: int, *, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Окружение дочернего Uvicorn: prod-режим, порты и SelectorEventLoop."""
    env = dict(os.environ if base is None else base)
    env.update(_PREBUILT_ENV)
    env.update(
        {
            'REFLEX_FRONTEND_PORT': str(port),
            'REFLEX_BACKEND_PORT': str(port),
            'SISYPHUS_BACKEND_HOST': host,
        }
    )
    return env


def prebuilt_command(host: str, port: int) -> list[str]:
    """Команда прямого запуска backend-фабрики Reflex без компиляции."""
    return [
        sys.executable,
        '-m',
        'uvicorn',
        '--host',
        host,
        '--port',
        str(port),
        '--factory',
        'reflex.utils.exec:_backend_app',
        '--log-level',
        os.getenv('SISYPHUS_UI_LOG_LEVEL', 'warning'),
    ]


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description='Запуск Reflex UI в prod-режиме')
    parser.add_argument(
        '--prebuilt',
        action='store_true',
        help='не компилировать и не собирать фронтенд: смонтировать готовый .web/build/client',
    )
    parser.add_argument('--host', default=os.getenv('SISYPHUS_BACKEND_HOST', DEFAULT_HOST))
    parser.add_argument('--port', type=int, default=DEFAULT_PORT)
    return parser.parse_args(list(argv) if argv is not None else None)


def main(argv: Sequence[str] | None = None, *, root: Path | None = None) -> int:
    """Запустить `reflex run --env prod` или готовый бандл с `--prebuilt`."""
    args = _parse_args(argv)
    base = (root or Path.cwd()).resolve()
    if args.prebuilt:
        if not prebuilt_ready(base):
            sys.stderr.write(
                f'--prebuilt: нет собранного фронтенда {base / PREBUILT_INDEX}; '
                'сначала выполните `reflex compile` или обычный запуск\n'
            )
            return 2
        return subprocess.call(  # noqa: S603 - argv из фиксированного prebuilt_command
            prebuilt_command(args.host, args.port),
            cwd=base,
            env=prebuilt_env(args.host, args.port),
        )
    env = {
        **os.environ,
        'REFLEX_USE_GRANIAN': 'false',
        'UVICORN_LOOP': LOOP_FACTORY,
    }
    return subprocess.call(
        [sys.executable, '-m', 'reflex', 'run', '--env', 'prod'],
        cwd=base,
        env=env,
    )


if __name__ == '__main__':  # pragma: no cover - запуск процесса
    raise SystemExit(main())
