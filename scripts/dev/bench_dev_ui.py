"""Запуск отдельного Reflex dev-UI бенчмарков из корня репозитория."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

__all__ = ['main']

_ROOT = Path(__file__).resolve().parents[2]
_UI_DIR = _ROOT / 'devtools' / 'bench' / 'ui'


def main() -> int:
    """Запустить production-сборку standalone dev-UI на одном порту :8914."""
    env = {**os.environ, 'REFLEX_USE_GRANIAN': 'false'}
    completed = subprocess.run(
        (sys.executable, '-m', 'reflex', 'run', '--env', 'prod'),
        cwd=_UI_DIR,
        env=env,
        check=False,
    )
    return int(completed.returncode)


if __name__ == '__main__':
    raise SystemExit(main())
