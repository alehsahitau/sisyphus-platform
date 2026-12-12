"""Общие helpers для тестов логирования/наблюдаемости."""

from __future__ import annotations

import io
import json
from typing import Any

from src.infrastructure.logging import AppLogger, LoggingConfig, setup_logging
from tests.unit.agent_core._fakes import ToolSupportingFakeModel

_FakeModel = ToolSupportingFakeModel


def _capture_json_logs() -> tuple[io.StringIO, AppLogger]:
    """Настроить логгер с выводом JSON в буфер памяти."""
    buf = io.StringIO()
    cfg = LoggingConfig.load()
    logger = setup_logging(config=cfg, level='DEBUG', json_format=True, stream=buf, mask=True, force=True)
    return buf, logger


def _parse_json_lines(buf: io.StringIO) -> list[dict[str, Any]]:
    """Разобрать все JSON-строки из буфера логгера."""
    raw = buf.getvalue().strip()
    if not raw:
        return []
    return [json.loads(line) for line in raw.splitlines() if line.strip()]


__all__ = ['_FakeModel', '_capture_json_logs', '_parse_json_lines']
