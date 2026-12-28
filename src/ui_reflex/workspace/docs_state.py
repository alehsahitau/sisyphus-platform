"""Состояние раздела «Документация»: навигация и чтение справки.

Функции `sections/docs.py` меняют только поля этого состояния; маршрут и
общий интерфейс остаются у `WorkspaceState`. Справку отдаёт прикладной сервис
из контейнера, поэтому state не знает путь и файловый адаптер.
"""

from __future__ import annotations

import reflex as rx

from src.application.identity.user_locale import DEFAULT_LOCALE
from src.bootstrap import get_app_container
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
    #: Номер выбора документа: поздний ответ чтения сверяется с ним и отбрасывается.
    _selection_seq: int = 0

    @rx.var
    def has_docs(self) -> bool:
        """Есть ли документы для списка навигации."""
        return bool(self.docs)

    @rx.var
    def has_docs_document(self) -> bool:
        """Выбран ли документ реестра для просмотра."""
        return bool(self.docs_selected)

    def selection_token(self) -> int:
        """Текущая версия выбора: маршрут сверяет её после ожидания каталога."""
        return self._selection_seq

    async def load_documents(self) -> None:
        """Перечитать навигацию по справке без блокировки event loop."""
        await refresh_documents(self, get_app_container().user_docs_service)

    @rx.event
    async def open_doc(self, path: str) -> None:
        """Открыть документ реестра по относительному пути."""
        self._selection_seq += 1
        selection = self._selection_seq
        await open_document(self, get_app_container().user_docs_service, path, selection=selection)

    def clear_document(self) -> None:
        """Сбросить выбранный документ и отменить незавершённое чтение."""
        self._selection_seq += 1
        close_document(self)

    @rx.event
    async def close_doc(self) -> None:
        """Сбросить выбранный документ."""
        self.clear_document()

    def reset_content(self) -> None:
        """Убрать справку при смене/утрате principal."""
        self._selection_seq += 1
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
