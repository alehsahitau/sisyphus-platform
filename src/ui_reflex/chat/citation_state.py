"""Evidence Drawer: ленивая загрузка owner-scoped деталей источника citation.

Mixin наследуют поверхности диалога (основной чат, поддержка): у каждой свой
открытый источник и свой загруженный detail, но общий код загрузки. В состоянии
живут только UI-идентификаторы и текущий безопасный detail; excerpt не попадает
в localStorage и очищается при закрытии, смене разговора или пользователя.
Запросы идут через container-surface `get_citation_detail_query` с principal
сессии; устаревший ответ отсекается номером запроса.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import reflex as rx

from src.application.citations import (
    CITATION_DETAIL_STATUS_CHANGED,
    CITATION_DETAIL_STATUS_UNAVAILABLE,
    CITATION_DETAIL_STATUSES,
    CITATION_STATUS_CONFIRMED,
    MAX_CITATION_EXCERPT_CHARS,
    MAX_CITATION_LABEL_CHARS,
    citation_from_payload,
)
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n import resolve

__all__ = ['CitationDrawerMixin']

_log = get_logger(__name__)


def _valid_citation(kind: str, ref: str) -> bool:
    """Проверить закрытый вид и канонический ref до обращения к контейнеру."""
    return citation_from_payload({'kind': kind, 'ref': ref, 'status': CITATION_STATUS_CONFIRMED}) is not None


def _focus_chip_script(kind: str, ref: str) -> Any:
    """Вернуть фокус на исходный чип источника после закрытия шторки."""
    if not kind or not ref:
        return None
    return rx.call_script(
        'requestAnimationFrame(() => {'
        f'const kind = {json.dumps(kind)};'
        f'const ref = {json.dumps(ref)};'
        "const matches = (node) => !!node && node.getAttribute('data-citation-chip') === 'true'"
        " && node.getAttribute('data-citation-kind') === kind && node.getAttribute('data-citation-ref') === ref;"
        'const saved = window.__sisCitationTrigger;'
        'const chip = matches(saved) && saved.isConnected ? saved : '
        "Array.from(document.querySelectorAll('[data-citation-chip]')).filter(matches).at(-1);"
        'window.__sisCitationTrigger = null;'
        'chip?.focus();'
        '})'
    )


class CitationDrawerMixin(rx.State, mixin=True):
    """Состояние Evidence Drawer и загрузки деталей citation для поверхностей чата."""

    if TYPE_CHECKING:
        locale: str

        async def _principal(self) -> str | None: ...

    #: Открыта ли шторка деталей (controlled `rx.drawer.root`).
    citation_drawer_open: bool = False
    citation_loading: bool = False
    #: Выбранный источник — только на время открытой шторки.
    citation_kind: str = ''
    citation_ref: str = ''
    #: Загруженный detail: статус, безопасная подпись, bounded excerpt.
    citation_status: str = ''
    citation_label: str = ''
    citation_excerpt: str = ''
    citation_truncated: bool = False
    citation_error: str = ''
    #: Поколение запроса: поздний ответ прошлого источника/закрытия отбрасывается.
    _citation_request_seq: int = 0

    def reset_citation_drawer(self) -> None:
        """Закрыть шторку и забыть detail при сбросе разговора или пользователя."""
        self._citation_request_seq += 1
        self.citation_drawer_open = False
        self.citation_loading = False
        self.citation_kind = ''
        self.citation_ref = ''
        self.citation_status = ''
        self.citation_label = ''
        self.citation_excerpt = ''
        self.citation_truncated = False
        self.citation_error = ''

    def _close_citation_drawer(self) -> Any:
        """Очистить transient-поля и вернуть фокус на исходный чип."""
        kind = self.citation_kind
        ref = self.citation_ref
        self.reset_citation_drawer()
        return _focus_chip_script(kind, ref)

    def _apply_citation_detail(self, detail: Any) -> None:
        """Сохранить безопасный detail; новый текст не выдаётся за старую цитату."""
        status = str(getattr(detail, 'status', '') or '').strip()
        if status not in CITATION_DETAIL_STATUSES:
            status = CITATION_DETAIL_STATUS_UNAVAILABLE
        self.citation_status = status
        self.citation_loading = False
        self.citation_error = ''
        if status == CITATION_DETAIL_STATUS_UNAVAILABLE:
            self.citation_label = ''
            self.citation_excerpt = ''
            self.citation_truncated = False
            return
        self.citation_label = str(getattr(detail, 'label', '') or '')[:MAX_CITATION_LABEL_CHARS]
        if status == CITATION_DETAIL_STATUS_CHANGED:
            self.citation_excerpt = ''
            self.citation_truncated = False
            return
        self.citation_excerpt = str(getattr(detail, 'excerpt', '') or '')[:MAX_CITATION_EXCERPT_CHARS]
        self.citation_truncated = bool(getattr(detail, 'truncated', False))

    async def _load_citation_detail(self, *, user_id: str, kind: str, ref: str, seq: int) -> None:
        """Прочитать detail владельца и применить его, только если запрос актуален."""
        try:
            detail = await get_app_container().get_citation_detail_query.execute(
                user_id=user_id,
                kind=kind,
                ref=ref,
            )
        except Exception as exc:  # noqa: BLE001 - граница адаптера: ошибка показывается в drawer
            _log.warning(
                'reflex: детали источника не прочитаны',
                extra={'kind': kind, 'error_type': type(exc).__name__},
            )
            if seq == self._citation_request_seq and self.citation_drawer_open:
                self.citation_loading = False
                self.citation_error = resolve('chat.citation.error', self.locale)
            return
        if seq != self._citation_request_seq or not self.citation_drawer_open:
            return
        if self.citation_kind != kind or self.citation_ref != ref:
            return
        self._apply_citation_detail(detail)

    @rx.event
    async def open_citation(self, kind: str, ref: str) -> Any:
        """Открыть Evidence Drawer и лениво загрузить детали выбранного источника."""
        cleaned_kind = kind.strip() if isinstance(kind, str) else ''
        cleaned_ref = ref.strip() if isinstance(ref, str) else ''
        if not _valid_citation(cleaned_kind, cleaned_ref):
            return
        if (
            self.citation_drawer_open
            and self.citation_loading
            and self.citation_kind == cleaned_kind
            and self.citation_ref == cleaned_ref
        ):
            return
        self._citation_request_seq += 1
        seq = self._citation_request_seq
        user_id = await self._principal()
        if user_id is None:
            self.reset_citation_drawer()
            return
        if seq != self._citation_request_seq:
            return
        self.citation_drawer_open = True
        self.citation_loading = True
        self.citation_kind = cleaned_kind
        self.citation_ref = cleaned_ref
        self.citation_status = ''
        self.citation_label = ''
        self.citation_excerpt = ''
        self.citation_truncated = False
        self.citation_error = ''
        yield
        await self._load_citation_detail(user_id=user_id, kind=cleaned_kind, ref=cleaned_ref, seq=seq)

    @rx.event
    async def retry_citation(self) -> Any:
        """Повторить загрузку деталей текущего источника после ошибки."""
        if not self.citation_drawer_open or self.citation_loading:
            return
        kind = self.citation_kind
        ref = self.citation_ref
        if not _valid_citation(kind, ref):
            return
        self._citation_request_seq += 1
        seq = self._citation_request_seq
        user_id = await self._principal()
        if seq != self._citation_request_seq:
            return
        if user_id is None:
            if self.citation_drawer_open:
                self.citation_loading = False
                self.citation_error = resolve('chat.notice.auth_required', self.locale)
            return
        if not self.citation_drawer_open:
            return
        self.citation_loading = True
        self.citation_status = ''
        self.citation_label = ''
        self.citation_excerpt = ''
        self.citation_truncated = False
        self.citation_error = ''
        yield
        await self._load_citation_detail(user_id=user_id, kind=kind, ref=ref, seq=seq)

    @rx.event
    def set_citation_drawer_open(self, value: bool) -> Any:
        """Обработать controlled `on_open_change` Radix: закрытие чистит detail."""
        if value:
            if self.citation_kind and self.citation_ref:
                self.citation_drawer_open = True
            return None
        return self._close_citation_drawer()

    @rx.event
    def close_citation_drawer(self) -> Any:
        """Закрыть Evidence Drawer кнопкой и вернуть фокус на чип."""
        return self._close_citation_drawer()
