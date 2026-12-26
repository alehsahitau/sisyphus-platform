"""Состояние раздела «Исследования»: форма, карточки задач и read-only результат.

Экран читает прикладные запросы и сценарии через `sections/research.py`;
навигация и владелец маршрута — `WorkspaceState`, поэтому опрос проверяет
текущий раздел у соседнего состояния и не работает на других экранах.
"""

from __future__ import annotations

from collections.abc import AsyncIterator  # noqa: TC003 - Reflex резолвит аннотации в рантайме
from typing import Any

import reflex as rx

from src.application.identity.user_locale import DEFAULT_LOCALE
from src.bootstrap import get_app_container
from src.ui_reflex.i18n import resolve
from src.ui_reflex.runtime import notify_runtime
from src.ui_reflex.workspace.sections.research import (
    RESEARCH_QUESTION_MAX_CHARS,
    RESEARCH_TITLE_MAX_CHARS,
    cancel_research as cancel_research_section,
    load_research as load_research_section,
    load_result as load_result_section,
    start_research as start_research_section,
)
from src.ui_reflex.workspace.support import ensure_principal

__all__ = ['ResearchTasksState']


class ResearchTasksState(rx.State):
    """Фоновые исследования владельца: только JSON-примитивы в публичных полях."""

    #: Язык интерфейса из подтверждённой сессии — зеркало для read-моделей.
    locale: str = DEFAULT_LOCALE
    research_tasks: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    research_loading: bool = False
    #: Первичная загрузка не удалась: экран различает ошибку и пустой список.
    research_load_failed: bool = False
    research_submitting: bool = False
    #: Идёт действие по конкретной задаче: кнопка этой карточки блокируется.
    research_action_id: str = ''
    research_title: str = ''
    research_question: str = ''
    research_notice: str = ''
    research_notice_kind: str = 'info'
    result_open: bool = False
    result_task_id: str = ''
    result_title: str = ''
    result_question: str = ''
    result_text: str = ''
    result_loading: bool = False
    result_error: str = ''
    #: Активный LISTEN/NOTIFY: опрос становится редкой сверкой, будит событие.
    notify_active: bool = False
    notify_poll_ms: int = 12_000

    @rx.var
    def has_research_tasks(self) -> bool:
        """Есть ли задачи для списка."""
        return bool(self.research_tasks)

    @rx.var
    def can_start_research(self) -> bool:
        """Форма заполнена: пустая задача не уходит в сценарий."""
        return bool(self.research_title.strip()) and bool(self.research_question.strip())

    @rx.var
    def has_result_text(self) -> bool:
        """Есть ли текст результата для показа в диалоге."""
        return bool(self.result_text)

    async def load_section_data(self, container: Any, *, user_id: str) -> None:
        """Plain-метод для оркестратора `_load_section('research')`."""
        notify_runtime.sync_poll_state(self)
        await load_research_section(self, container, user_id=user_id)

    @rx.event
    async def load_research(self) -> None:
        """Перечитать список исследований."""
        if self._busy():
            return
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await self._load(user_id)

    @rx.event
    async def refresh_research(self) -> None:
        """Явное «Обновить»: перечитать список без наложения на действие."""
        if self._busy():
            return
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await self._load(user_id)

    @rx.event
    async def poll_research(self) -> None:
        """Обновить карточки по таймеру, только пока открыт раздел «Исследования»."""
        notify_runtime.sync_poll_state(self)
        await self._refresh_active_section()

    @rx.event(background=True)
    async def on_notify_wake(self) -> None:
        """Перечитать исследования по сигналу LISTEN/NOTIFY на открытом разделе."""
        notify_runtime.sync_poll_state(self)
        await self._refresh_active_section()

    async def _refresh_active_section(self) -> None:
        """Общая часть опроса и пробуждения: чужой раздел и занятость не трогает."""
        from src.ui_reflex.workspace.state import WorkspaceState  # noqa: PLC0415 - разрыв цикла импортов

        try:
            workspace: Any = await self.get_state(WorkspaceState)
        except Exception:  # noqa: BLE001 - вне event-контекста опрос не нужен
            return
        if str(getattr(workspace, 'section', '')) != 'research' or self._busy():
            return
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await self._load(user_id, quiet=True)

    @rx.event
    def set_title(self, value: str) -> None:
        """Обновить название исследования в форме."""
        self.research_title = str(value or '')

    @rx.event
    def set_question(self, value: str) -> None:
        """Обновить вопрос исследования в форме."""
        self.research_question = str(value or '')

    @rx.event
    async def start_research(self, form_data: dict[str, str] | None = None) -> AsyncIterator[None]:
        """Запустить исследование из формы, очистить её при успехе и обновить список."""
        del form_data
        if self.research_submitting or self.research_action_id:
            return
        # Замок ставится до первого await: два быстрых клика не создадут дубль.
        self.research_submitting = True
        try:
            user_id = await ensure_principal(self)
            if user_id is None:
                return
            title = self.research_title.strip()
            question = self.research_question.strip()
            if not title or not question:
                self._set_notice(resolve('research.error_required', self.locale), 'error')
                return
            if len(title) > RESEARCH_TITLE_MAX_CHARS:
                self._set_notice(
                    resolve('research.error_title_too_long', self.locale, limit=RESEARCH_TITLE_MAX_CHARS),
                    'error',
                )
                return
            if len(question) > RESEARCH_QUESTION_MAX_CHARS:
                self._set_notice(
                    resolve('research.error_question_too_long', self.locale, limit=RESEARCH_QUESTION_MAX_CHARS),
                    'error',
                )
                return
            self._set_notice('', 'info')
            yield
            await start_research_section(
                self,
                get_app_container(),
                user_id=user_id,
                title=title,
                question=question,
            )
            await self._load(user_id, keep_notice=True)
        finally:
            self.research_submitting = False

    @rx.event
    async def cancel_research(self, research_task_id: str) -> AsyncIterator[None]:
        """Отменить задачу владельца; владелец берётся из подтверждённой сессии."""
        if self.research_submitting or self.research_action_id:
            return
        target = str(research_task_id or '').strip()
        if not target:
            return
        # Замок ставится до первого await: повторный клик не отменит дважды.
        self.research_action_id = target
        try:
            user_id = await ensure_principal(self)
            if user_id is None:
                return
            self._set_notice('', 'info')
            yield
            await cancel_research_section(
                self,
                get_app_container(),
                user_id=user_id,
                research_task_id=target,
            )
            await self._load(user_id, keep_notice=True)
        finally:
            self.research_action_id = ''

    @rx.event
    async def open_result(self, research_task_id: str) -> AsyncIterator[None]:
        """Открыть read-only результат задачи из уже загруженного списка владельца."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        target = str(research_task_id or '').strip()
        if not target:
            return
        card = next((item for item in self.research_tasks if item.get('research_task_id') == target), None)
        if card is None:
            self._set_notice(resolve('research.error_result_not_found', self.locale), 'error')
            return
        if self.result_open and self.result_task_id == target and self.result_loading:
            return
        self.result_open = True
        self.result_task_id = target
        self.result_title = str(card.get('title') or '')
        self.result_question = str(card.get('question') or '')
        self.result_text = ''
        self.result_error = ''
        self.result_loading = True
        yield
        try:
            await load_result_section(
                self,
                get_app_container(),
                user_id=user_id,
                research_task_id=target,
            )
        finally:
            if self.result_open and self.result_task_id == target:
                self.result_loading = False

    @rx.event
    def close_result(self) -> None:
        """Закрыть диалог результата и погасить незавершённую загрузку."""
        self._clear_result()

    @rx.event
    def set_result_open(self, is_open: bool) -> None:
        """Закрыть диалог по Escape или клику вне окна."""
        if not is_open:
            self._clear_result()

    def _clear_result(self) -> None:
        """Сбросить поля read-only диалога результата."""
        self.result_open = False
        self.result_task_id = ''
        self.result_title = ''
        self.result_question = ''
        self.result_text = ''
        self.result_loading = False
        self.result_error = ''

    def _busy(self) -> bool:
        """Идёт загрузка, отправка или действие по карточке."""
        return bool(self.research_loading or self.research_submitting or self.research_action_id)

    def _set_notice(self, text: str, kind: str) -> None:
        """Записать сообщение и его тон одной операцией."""
        self.research_notice = text
        self.research_notice_kind = kind

    async def _load(self, user_id: str, *, quiet: bool = False, keep_notice: bool = False) -> None:
        await load_research_section(
            self,
            get_app_container(),
            user_id=user_id,
            quiet=quiet,
            keep_notice=keep_notice,
        )

    def reset_content(self) -> None:
        """Сбросить исследования при смене/утрате principal."""
        self.research_tasks = []
        self.research_loading = False
        self.research_load_failed = False
        self.research_submitting = False
        self.research_action_id = ''
        self.research_title = ''
        self.research_question = ''
        self.research_notice = ''
        self.research_notice_kind = 'info'
        self.notify_active = False
        self.notify_poll_ms = 12_000
        self._clear_result()

    def clear_notice(self) -> None:
        """Уход из раздела не показывает прошлое сообщение как состояние."""
        self.research_notice = ''
        self.research_notice_kind = 'info'
