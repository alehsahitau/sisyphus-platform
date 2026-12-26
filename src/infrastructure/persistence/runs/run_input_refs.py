"""Сериализация непрозрачных `secret_refs` в `app.run_inputs`."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from src.application.secrets.dto import RunSecretRef, parse_run_secret_refs

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = ['refs_from_json', 'refs_to_json']


def refs_to_json(refs: Sequence[RunSecretRef] | None) -> Jsonb | None:
    """Преобразовать ссылки в JSONB-параметр; пустой снимок — `NULL`."""
    if not refs:
        return None
    return Jsonb([item.to_dict() for item in refs])


def refs_from_json(raw: Any) -> tuple[RunSecretRef, ...]:
    """Разобрать JSONB-значение, пропуская повреждённые/лишние поля."""
    if not isinstance(raw, list):
        return ()
    return parse_run_secret_refs(raw)
