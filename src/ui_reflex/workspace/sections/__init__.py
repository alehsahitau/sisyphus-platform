"""Логика разделов workspace без Reflex-событий.

Каждый модуль меняет только поля своего `Protocol`-представления и не
импортирует UI-слой (`components/`): так функции разделов проверяются без
поднятия `WorkspaceState`.
"""

from __future__ import annotations

__all__: list[str] = []
