"""Quality-гейт: скан предметной лексики и мёртвых UI-токенов."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from devtools.sync.domain_trace import main

if __name__ == '__main__':
    raise SystemExit(main())
