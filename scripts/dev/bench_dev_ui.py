"""Запуск отдельного Reflex dev-UI бенчмарков из корня репозитория."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

__all__ = ['main']

_ROOT = Path(__file__).resolve().parents[2]
_UI_DIR = _ROOT / 'devtools' / 'bench' / 'ui'


def main() -> int:
    """Запустить `reflex run` в каталоге standalone dev-UI."""
    completed = subprocess.run(
        (sys.executable, '-m', 'reflex', 'run', '--env', 'dev'),
        cwd=_UI_DIR,
        check=False,
    )
    return int(completed.returncode)


if __name__ == '__main__':
    raise SystemExit(main())
