"""Справка workspace: навигация и чтение без импорта Reflex-состояния.

Функции меняют только переданное представление, поэтому проверяются без
поднятия `WorkspaceState`; сам state остаётся тонким фасадом. Доступ к
справке идёт через прикладной сервис из контейнера, а не через файловый I/O.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Protocol

from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve

if TYPE_CHECKING:
    from src.application.support.docs import UserDocsService

__all__ = ['DocsView', 'close_document', 'open_document', 'refresh_documents']


class DocsView(Protocol):
    """Поля справки, которые обновляет раздел."""

    docs: list[dict[str, str]]
    docs_selected: str
    docs_title: str
    docs_body: str
    docs_notice: str
    docs_notice_kind: str
    locale: str


def _locale(view: DocsView) -> str:
    """Язык представления; фейк без поля получает RU-фолбэк."""
    return str(getattr(view, 'locale', DEFAULT_LOCALE))


def _notify(view: DocsView, text: str, kind: str = 'info') -> None:
    """Записать сообщение справки и его тон одной операцией."""
    view.docs_notice = text
    view.docs_notice_kind = kind


async def refresh_documents(view: DocsView, service: UserDocsService) -> None:
    """Перечитать навигацию по справке без блокировки event loop."""
    view.docs = await asyncio.to_thread(service.load_documents)
    _notify(view, '' if view.docs else resolve('workspace.docs.notice_unavailable', _locale(view)))


async def open_document(view: DocsView, service: UserDocsService, path: str) -> None:
    """Открыть документ реестра по относительному пути.

    Путь не доверенный: сервис не выпускает за пределы каталога справки
    и не читает не-markdown файлы.
    """
    document = await asyncio.to_thread(service.read_document, path)
    if document is None:
        view.docs_selected = ''
        view.docs_title = ''
        view.docs_body = ''
        _notify(view, resolve('workspace.docs.notice_not_found', _locale(view)), 'error')
        return
    title, body = document
    view.docs_selected = path
    view.docs_title = title
    view.docs_body = body
    _notify(view, '')


def close_document(view: DocsView) -> None:
    """Сбросить выбранный документ."""
    view.docs_selected = ''
    view.docs_title = ''
    view.docs_body = ''
    _notify(view, '')
