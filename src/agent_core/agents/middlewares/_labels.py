"""Общий резолвер читаемого имени модели для структурных логов."""

from __future__ import annotations

from typing import Any

from src.agent_core.models.identity import get_model_identifier


def model_label(model: Any) -> str:
    """Вернуть читаемый идентификатор модели по единому приоритету identity."""
    return get_model_identifier(model) or 'unknown'
