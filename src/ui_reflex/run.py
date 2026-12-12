"""Запуск Reflex UI в prod-режиме с совместимым event loop.

`reflex run --env prod` по умолчанию использует Granian/Uvicorn, которые на Windows
создают `ProactorEventLoop`; psycopg async с ним не работает. Здесь:
    * принудительно выбирается Uvicorn (`REFLEX_USE_GRANIAN=false`);
    * задаётся кастомный loop factory (`UVICORN_LOOP`), который возвращает
      `SelectorEventLoop` для backend-процесса.

`UVICORN_LOOP` читается CLI Uvicorn (`auto_envvar_prefix="UVICORN"`), поэтому
дочерний `python -m uvicorn` получает тот же loop. Компиляция фронтенда идёт в
обычном процессе и не затрагивается.
"""

from __future__ import annotations

import os
import subprocess
import sys

__all__ = ['LOOP_FACTORY', 'main']

#: Путь к фабрике для `uvicorn --loop`.
LOOP_FACTORY = 'src.ui_reflex.runtime.loop:selector_loop_factory'


def main() -> int:
    """Запустить `reflex run --env prod` с SelectorEventLoop для backend'а."""
    env = {
        **os.environ,
        'REFLEX_USE_GRANIAN': 'false',
        'UVICORN_LOOP': LOOP_FACTORY,
    }
    return subprocess.call(
        [sys.executable, '-m', 'reflex', 'run', '--env', 'prod'],
        env=env,
    )


if __name__ == '__main__':  # pragma: no cover - запуск процесса
    raise SystemExit(main())
