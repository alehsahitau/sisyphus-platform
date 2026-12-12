"""Точка входа: `python -m devtools.audit`."""

from __future__ import annotations

import sys

from devtools.audit.cli import main

if __name__ == '__main__':
    sys.exit(main())
