"""Состояние read-only просмотра разговора по ссылке.

Отдельное состояние от `ChatState`: у зрителя нет ни черновика, ни HITL, ни
наблюдения запуска. Единственный источник данных — замороженный срез сообщений,
который вернул `GetSharedConversationQuery`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

import reflex as rx

from src.application.chat_attachments import split_prompt_and_attachments
from src.application.conversations.sharing import EXPIRED_SHARE_MESSAGE
from src.application.errors import ApplicationError
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.auth.state import PrincipalState
from src.ui_reflex.charts.plotly_spec import extract_plotly_charts
from src.ui_reflex.chat.sharing_flag import _sharing_enabled
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, LOCALES, resolve
from src.ui_reflex.i18n.dates import format_short_datetime
from src.ui_reflex.workspace.navigation import router_param

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

_log = get_logger(__name__)

__all__ = ['SharedChatState', 'normalize_share_messages']


def normalize_share_messages(messages: Iterable[Any]) -> list[dict[str, Any]]:
    """Построить строки read-only ленты: вложения и графики в JSON-примитивах.

    Текст ответа ассистента очищается от plotly-блоков тем же парсером, что
    и лента чата; у сообщения без графиков ключ `charts` не добавляется,
    чтобы форма строки совпадала с прежней. У пользовательской реплики
    скрытые тела `<attached_file>` заменяются безопасными метаданными вложений.
    """
    rows: list[dict[str, Any]] = []
    for message in messages:
        role = str(getattr(message, 'role', '') or '')
        text = str(getattr(message, 'content', '') or '')
        caveat = str(getattr(message, 'caveat', '') or '')
        row: dict[str, Any] = {'role': role, 'text': text, 'caveat': caveat}
        if role == 'user':
            visible_text, attached_files = split_prompt_and_attachments(text)
            row['text'] = visible_text
            if attached_files:
                row['attached_files'] = attached_files
        elif role == 'assistant':
            stripped, charts = extract_plotly_charts(text)
            row['text'] = stripped
            if charts:
                row['charts'] = charts
        rows.append(row)
    return rows


def _format_time(value: datetime | None, locale: str = DEFAULT_LOCALE) -> str:
    """Подпись «срез на …» для шапки просмотра по локали зрителя."""
    return format_short_datetime(value, locale) if value is not None else ''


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
    messages: list[dict[str, str | list[dict[str, str]]]] = []  # noqa: RUF012 - class-level state Reflex
    notice: str = ''
    shared_at_label: str = ''
    shared_at_iso: str = ''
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

    async def _sync_locale(self) -> None:
        """Подставить язык аккаунта из загруженного principal; аноним остаётся RU."""
        try:
            principal: Any = await self.get_state(PrincipalState)
        except Exception as exc:  # noqa: BLE001 - вне event-контекста/без сессии язык по умолчанию
            _log.debug('reflex: язык просмотра по ссылке по умолчанию', extra={'error_type': type(exc).__name__})
            return
        candidate = str(getattr(principal, 'locale', '') or '').strip().lower()
        if candidate in LOCALES:
            self.locale = candidate

    @rx.event
    async def on_load_share(self) -> None:
        """Открыть замороженный срез по токену из URL без требования входа."""
        await self._sync_locale()
        self._reset()
        token = router_param(self.router, 'token').strip()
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
            self.shared_at_label = _format_time(page.shared_at, self.locale)
            self.shared_at_iso = page.shared_at.isoformat() if page.shared_at is not None else ''
            # Аннотация поля — JSON-примитивы для контракта состояния;
            # вложения и графики хранятся как вложенные словари и списки.
            self.messages = cast(
                'list[dict[str, str | list[dict[str, str]]]]',
                normalize_share_messages(page.messages),
            )
        self.loaded = True

    def _reset(self) -> None:
        """Очистить предыдущий срез перед загрузкой."""
        self.conversation_title = ''
        self.messages = []
        self.notice = ''
        self.shared_at_label = ''
        self.shared_at_iso = ''
        self.loaded = False
