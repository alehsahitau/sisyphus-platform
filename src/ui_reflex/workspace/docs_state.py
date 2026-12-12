"""Состояние раздела «Документация»: навигация и чтение справки.

Функции `sections/docs.py` меняют только поля этого состояния; маршрут и
общий интерфейс остаются у `WorkspaceState`. Текст справки — данные поставки,
поэтому здесь нет обращений к контейнеру.
"""

from __future__ import annotations

import reflex as rx

from src.application.identity.user_locale import DEFAULT_LOCALE
from src.ui_reflex.workspace.sections.docs import (
    close_document,
    open_document,
    refresh_documents,
)

__all__ = ['DocsState']


class DocsState(rx.State):
    """Справка workspace: список документов и открытый текст."""

    #: Язык интерфейса из подтверждённой сессии — зеркало для read-моделей.
    locale: str = DEFAULT_LOCALE
    docs: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    docs_selected: str = ''
    docs_title: str = ''
    docs_body: str = ''
    docs_notice: str = ''
    docs_notice_kind: str = 'info'

    @rx.var
    def has_docs(self) -> bool:
        """Есть ли документы для списка навигации."""
        return bool(self.docs)

    @rx.var
    def has_docs_document(self) -> bool:
        """Выбран ли документ реестра для просмотра."""
        return bool(self.docs_selected)

    async def load_documents(self) -> None:
        """Перечитать навигацию по справке без блокировки event loop."""
        await refresh_documents(self)

    @rx.event
    async def open_doc(self, path: str) -> None:
        """Открыть документ реестра по относительному пути."""
        await open_document(self, path)

    def clear_document(self) -> None:
        """Сбросить выбранный документ без event-обёртки."""
        close_document(self)

    @rx.event
    async def close_doc(self) -> None:
        """Сбросить выбранный документ."""
        self.clear_document()

    def reset_content(self) -> None:
        """Убрать справку при смене/утрате principal."""
        self.locale = DEFAULT_LOCALE
        self.docs = []
        self.docs_selected = ''
        self.docs_title = ''
        self.docs_body = ''
        self.docs_notice = ''
        self.docs_notice_kind = 'info'

    def clear_notice(self) -> None:
        """Уход из раздела не показывает прошлое сообщение как состояние."""
        self.docs_notice = ''
        self.docs_notice_kind = 'info'
