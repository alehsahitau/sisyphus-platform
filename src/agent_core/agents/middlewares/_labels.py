"""Общий резолвер читаемого имени модели для структурных логов."""

from __future__ import annotations

from typing import Any


def model_label(model: Any) -> str:
    """Вернуть читаемый идентификатор модели (`model`/`model_name`/класс)."""
    return str(getattr(model, 'model', getattr(model, 'model_name', 'unknown')))
