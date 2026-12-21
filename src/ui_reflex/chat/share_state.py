"""Состояние read-only просмотра разговора по ссылке.

Отдельное состояние от `ChatState`: у зрителя нет ни черновика, ни HITL, ни
наблюдения запуска. Единственный источник данных — замороженный срез сообщений,
который вернул `GetSharedConversationQuery`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import reflex as rx

from src.application.conversations.sharing import EXPIRED_SHARE_MESSAGE
from src.application.errors import ApplicationError
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.chat.state import _sharing_enabled
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve

if TYPE_CHECKING:
    from datetime import datetime

_log = get_logger(__name__)

__all__ = ['SharedChatState']


def _format_time(value: datetime | None) -> str:
    """Подпись «срез на …» для шапки просмотра."""
    return value.strftime('%d.%m.%Y %H:%M') if value is not None else ''


def _share_denial_notice(exc: ApplicationError, locale: str) -> str:
    """Локализованный отказ ссылки без серверного текста.

    Истёкшая ссылка сообщает «недействительна»; остальные отказы получают
    единое «недоступна», чтобы неизвестная, отозванная и удалённая не
    различались.
    """
    key = 'chat.share.link_invalid' if exc.message == EXPIRED_SHARE_MESSAGE else 'chat.share.link_unavailable'
    return resolve(key, locale)


class SharedChatState(rx.State):
    """Просмотр разговора по ссылке без возможности продолжить."""

    conversation_title: str = ''
    messages: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    notice: str = ''
    shared_at_label: str = ''
    loaded: bool = False
    sharing_enabled: bool = True
    locale: str = DEFAULT_LOCALE

    @rx.var
    def has_error(self) -> bool:
        """Показать экран отказа вместо расшифровки."""
        return self.notice != ''

    @rx.var
    def has_messages(self) -> bool:
        """Есть ли что показывать в срезе."""
        return bool(self.messages)

    @rx.event
    async def on_load_share(self) -> None:
        """Открыть замороженный срез по токену из URL без требования входа."""
        self._reset()
        token = str(dict(self.router.page.params or {}).get('token') or '').strip()
        self.sharing_enabled = _sharing_enabled()
        if not token:
            self.notice = resolve('chat.share.link_unavailable', self.locale)
            self.loaded = True
            return
        if not self.sharing_enabled:
            self.notice = resolve('chat.share.disabled', self.locale)
            self.loaded = True
            return
        try:
            container = get_app_container()
            await container.ensure_runtime_ready(check_llm_provider=False, run_startup_maintenance=False)
            # Ссылка — capability: получателю не нужна сессия.
            page = await container.get_shared_conversation_query.execute(token=token)
        except ApplicationError as exc:
            # Отказ приходит единым: серверный текст не показываем и не
            # различаем ссылки по коду; токен в лог не попадает.
            _log.warning(
                'reflex: ссылка отклонена',
                extra={'code': exc.code, 'error_type': type(exc).__name__},
            )
            self.notice = _share_denial_notice(exc, self.locale)
        except Exception as exc:  # noqa: BLE001 - граница адаптера
            _log.warning('reflex: ссылка не открыта', extra={'error_type': type(exc).__name__})
            self.notice = resolve('chat.share.open_failed', self.locale)
        else:
            self.conversation_title = page.title or resolve('chat.share.untitled', self.locale)
            self.shared_at_label = _format_time(page.shared_at)
            self.messages = [
                {'role': message.role, 'text': message.content, 'caveat': message.caveat or ''}
                for message in page.messages
            ]
        self.loaded = True

    def _reset(self) -> None:
        """Очистить предыдущий срез перед загрузкой."""
        self.conversation_title = ''
        self.messages = []
        self.notice = ''
        self.shared_at_label = ''
        self.loaded = False
