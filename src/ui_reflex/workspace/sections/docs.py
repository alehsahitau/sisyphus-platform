"""Справка workspace: навигация и чтение без импорта Reflex-состояния.

Функции меняют только переданное представление, поэтому проверяются без
поднятия `WorkspaceState`; сам state остаётся тонким фасадом. Доступ к
справке идёт через прикладной сервис из контейнера, а не через файловый I/O.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Protocol

from src.ui_reflex.i18n.catalog import resolve
from src.ui_reflex.workspace.sections._common import locale_of, set_section_notice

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


async def refresh_documents(view: DocsView, service: UserDocsService) -> None:
    """Перечитать навигацию по справке без блокировки event loop."""
    view.docs = await asyncio.to_thread(service.load_documents)
    set_section_notice(view, 'docs', '' if view.docs else resolve('workspace.docs.notice_unavailable', locale_of(view)))


def _selection_token(view: object) -> int:
    """Версия выбора документа: старый ответ чтения не применяется к новому."""
    return int(getattr(view, '_selection_seq', 0))


async def open_document(
    view: DocsView,
    service: UserDocsService,
    path: str,
    *,
    selection: int | None = None,
) -> None:
    """Открыть документ реестра по относительному пути.

    Путь не доверенный: сервис не выпускает за пределы каталога справки
    и не читает не-markdown файлы. Если за время чтения пользователь выбрал
    другое действие (`selection` устарел), поздний результат отбрасывается.
    """
    document = await asyncio.to_thread(service.read_document, path)
    if selection is not None and selection != _selection_token(view):
        return
    if document is None:
        view.docs_selected = ''
        view.docs_title = ''
        view.docs_body = ''
        set_section_notice(view, 'docs', resolve('workspace.docs.notice_not_found', locale_of(view)), 'error')
        return
    title, body = document
    view.docs_selected = path
    view.docs_title = title
    view.docs_body = body
    set_section_notice(view, 'docs', '')


def close_document(view: DocsView) -> None:
    """Сбросить выбранный документ."""
    view.docs_selected = ''
    view.docs_title = ''
    view.docs_body = ''
    set_section_notice(view, 'docs', '')
