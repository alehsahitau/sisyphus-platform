"""Совместимый фасад конфигурации трейсинга.

Каноническая реализация живёт в `src.infrastructure.config.observability`;
этот модуль сохраняет прежний путь импорта для существующих вызовов и
постепенной миграции.
"""

from __future__ import annotations

from src.infrastructure.config.observability import (
    PHOENIX_PROJECT_ENV,
    PHOENIX_PROJECT_NAME_ENV,
    ExportProtocol,
    PhoenixTracingConfig,
)

__all__ = [
    'PHOENIX_PROJECT_ENV',
    'PHOENIX_PROJECT_NAME_ENV',
    'ExportProtocol',
    'PhoenixTracingConfig',
]
