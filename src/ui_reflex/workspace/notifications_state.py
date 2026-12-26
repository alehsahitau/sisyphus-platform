"""Состояние колокольчика уведомлений: счётчик, список и действия.

Панель живёт в шапке и не зависит от текущего раздела; `WorkspaceState`
остаётся оркестратором маршрута и передаёт сюда только principal/locale.
"""

from __future__ import annotations

from collections.abc import AsyncIterator  # noqa: TC003 - Reflex резолвит аннотации в рантайме
from typing import Any

import reflex as rx

from src.application.identity.user_locale import DEFAULT_LOCALE
from src.bootstrap import get_app_container
from src.ui_reflex.i18n import resolve
from src.ui_reflex.runtime import notify_runtime
from src.ui_reflex.workspace.sections.notifications import (
    load_notifications,
    mark_all_read,
    open_notification,
    refresh_counter,
)
from src.ui_reflex.workspace.support import ensure_principal

__all__ = ['NotificationsState']


class NotificationsState(rx.State):
    """Уведомления владельца: только JSON-примитивы для панели."""

    locale: str = DEFAULT_LOCALE
    notifications_enabled: bool = False
    notifications: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    notifications_unread: int = 0
    notifications_label: str = ''
    notifications_aria: str = ''
    notifications_loading: bool = False
    notifications_error: bool = False
    notifications_missing: bool = False
    notifications_action_error: bool = False
    notifications_has_more: bool = False
    notifications_cursor_at: str = ''
    notifications_cursor_id: str = ''
    #: Активный LISTEN/NOTIFY: опрос становится редкой сверкой, будит событие.
    notify_active: bool = False
    notify_poll_ms: int = 12_000

    @rx.var
    def has_notifications(self) -> bool:
        """Есть ли записи для панели."""
        return bool(self.notifications)

    @rx.var
    def has_unread_notifications(self) -> bool:
        """Показывать ли бейдж непрочитанного."""
        return self.notifications_unread > 0

    @rx.var
    def notifications_empty(self) -> bool:
        """Список пуст, ошибки нет и загрузка завершена."""
        return not self.notifications and not self.notifications_error and not self.notifications_loading

    def loading_frame(self, locale: str) -> None:
        """Включить скелетон до чтения БД, сохранив язык владельца."""
        self.locale = locale
        self.notifications_loading = True
        self.notifications_aria = resolve('notifications.loading', locale)

    async def load_section_data(self, container: Any, *, user_id: str) -> None:
        """Plain-метод для оркестратора `_on_load_impl`/`refresh`."""
        notify_runtime.sync_poll_state(self)
        await load_notifications(self, container, user_id=user_id)

    @rx.event
    async def retry_notifications(self) -> AsyncIterator[None]:
        """Повторить загрузку колокольчика: скелетон виден до ответа."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        self.loading_frame(self.locale)
        yield
        await load_notifications(self, get_app_container(), user_id=user_id)

    @rx.event
    async def load_more_notifications(self) -> AsyncIterator[Any]:
        """Догрузить страницу; фокус остаётся на кнопке, пока она есть."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await load_notifications(self, get_app_container(), user_id=user_id, append=True)
        yield rx.call_script(
            "(() => { const more = document.querySelector('[data-notifications-more]'); "
            "const items = document.querySelectorAll('[data-notification]'); "
            "(more || items[items.length - 1] || document.getElementById('notifications-heading'))?.focus(); })()"
        )

    @rx.event
    async def navigate_notification(self, notification_id: str) -> Any:
        """Отметить уведомление прочитанным и открыть его артефакт."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return None
        path = await open_notification(
            self,
            get_app_container(),
            user_id=user_id,
            notification_id=str(notification_id or '').strip(),
        )
        if not path:
            await load_notifications(self, get_app_container(), user_id=user_id)
            self.notifications_missing = True
            return rx.call_script("document.getElementById('notifications-missing')?.focus()")
        return [
            rx.redirect(path),
            rx.call_script("setTimeout(() => document.getElementById('workspace-main')?.focus(), 0)"),
        ]

    @rx.event
    async def poll_notifications(self) -> None:
        """Обновить счётчик по таймеру, не перечитывая список."""
        notify_runtime.sync_poll_state(self)
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await refresh_counter(self, get_app_container(), user_id=user_id)

    @rx.event(background=True)
    async def on_notify_wake(self) -> None:
        """Обновить счётчик после сигнала LISTEN/NOTIFY без скелетона и списка."""
        notify_runtime.sync_poll_state(self)
        user_id = await ensure_principal(self)
        if user_id is None or not self.notifications_enabled:
            return
        await refresh_counter(self, get_app_container(), user_id=user_id)

    @rx.event
    async def mark_all_notifications(self) -> None:
        """Отметить все уведомления прочитанными."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await mark_all_read(self, get_app_container(), user_id=user_id)

    def reset_content(self) -> None:
        """Убрать уведомления при смене/утрате principal."""
        self.locale = DEFAULT_LOCALE
        self.notifications = []
        self.notifications_unread = 0
        self.notifications_label = ''
        self.notifications_aria = ''
        self.notifications_loading = False
        self.notifications_error = False
        self.notifications_missing = False
        self.notifications_action_error = False
        self.notifications_has_more = False
        self.notifications_cursor_at = ''
        self.notifications_cursor_id = ''
        self.notify_active = False
        self.notify_poll_ms = 12_000
