"""Точка входа `python -m devtools.sync`."""

from __future__ import annotations

import sys

from devtools.sync.cli import main

if __name__ == '__main__':
    sys.exit(main())
