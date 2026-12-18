"""Reflex-конфиг отдельного локального dev-UI бенчмарков."""

from __future__ import annotations

import sys
from pathlib import Path

import reflex as rx

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

config = rx.Config(
    app_name='bench_dev_ui',
    app_module_import='devtools.bench.ui_app',
    telemetry_enabled=False,
    show_built_with_reflex=False,
    backend_host='127.0.0.1',
    backend_port=8915,
    frontend_port=8914,
    cors_allowed_origins=['http://localhost:8914', 'http://127.0.0.1:8914'],
)
