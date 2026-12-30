"""Mixin состояния карточки окна контекста и `/compact` для `ChatState`.

Спроектирован как `rx.State(mixin=True)` без `@rx.event`: `ChatState` или
`ConversationCore` наследует поля напрямую и синхронно обновляет их в `_sync`
и `_reset_view` через `sync_context_inspector` / `reset_context_inspector`.
Все публичные поля — JSON-примитивы; текст пользовательского фокуса сюда не
пишется и не логируется.
"""

from __future__ import annotations

from collections.abc import Mapping  # noqa: TC003 - Reflex разрешает аннотации публичных методов State в рантайме
from typing import Any

import reflex as rx

from src.application.identity.user_locale import DEFAULT_LOCALE
from src.ui_reflex.projection.context import format_context_inspector

__all__ = ['ContextInspectorState']


class ContextInspectorState(rx.State, mixin=True):
    """Публичные поля вкладки «Контекст» для оценки окна и статуса сжатия."""

    _context_snapshot: dict[str, Any] | None = None
    _context_locale: str = ''
    has_context_inspector: bool = False
    context_inspector_title: str = ''
    context_usage_rows: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    has_context_usage_rows: bool = False
    context_fill_percent: int = 0
    has_context_fill_percent: bool = False
    context_compaction_status: str = ''
    context_compaction_text: str = ''
    has_context_compaction_status: bool = False

    def sync_context_inspector(
        self,
        raw_context: Mapping[str, Any] | None,
        *,
        locale: str = DEFAULT_LOCALE,
    ) -> None:
        """Синхронно обновить поля карточки из `run.terminal.context`."""
        if self._context_locale == locale and self._context_snapshot == raw_context:
            return
        view = format_context_inspector(raw_context, locale=locale)
        self._context_snapshot = dict(raw_context) if raw_context is not None else None
        self._context_locale = locale
        self.has_context_inspector = view.has_panel
        self.context_inspector_title = view.title
        self.context_usage_rows = list(view.rows)
        self.has_context_usage_rows = bool(view.rows)
        self.context_fill_percent = view.fill_percent
        self.has_context_fill_percent = view.has_fill_percent
        self.context_compaction_status = view.compaction_status
        self.context_compaction_text = view.compaction_text
        self.has_context_compaction_status = view.has_compaction_status

    def reset_context_inspector(self) -> None:
        """Сбросить карточку контекста при смене разговора или очистке вида."""
        self._context_snapshot = None
        self._context_locale = ''
        self.has_context_inspector = False
        self.context_inspector_title = ''
        self.context_usage_rows = []
        self.has_context_usage_rows = False
        self.context_fill_percent = 0
        self.has_context_fill_percent = False
        self.context_compaction_status = ''
        self.context_compaction_text = ''
        self.has_context_compaction_status = False
