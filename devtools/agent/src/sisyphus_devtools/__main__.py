"""Точка входа `python -m sisyphus_devtools`."""

from __future__ import annotations

import sys

from sisyphus_devtools import __version__
from sisyphus_devtools.cli import main

if __name__ == '__main__':
    if sys.argv[1:] == ['--version']:
        print(__version__)
        raise SystemExit(0)
    raise SystemExit(main())
