"""Чат поддержки в плавающем окне: отдельное состояние диалога.

Поддержка раньше жила в `ChatState` с закреплённым агентом, поэтому открытие
виджета сбрасывало текущий разговор основного чата, а лента и черновик
рендерились сразу в двух местах. Здесь у поддержки свой диалог: основной чат
не мутируется, а «Помощь» в рейле и круглая кнопка открывают одно окно.

Механика хода, журнала запуска, HITL и очереди наследуется из
`ConversationCore`; этот модуль отвечает только за жизнь виджета.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.application.support.constants import SUPPORT_AGENT_ID
from src.bootstrap import get_app_container
from src.ui_reflex.chat import drafts as chat_drafts, models as chat_models
from src.ui_reflex.chat.conversation import BUSY_STATUSES, ConversationCore
from src.ui_reflex.i18n import resolve
from src.ui_reflex.projection import run_status_label
from src.ui_reflex.workspace.navigation import router_path

__all__ = ['SupportChatState']


def _focus_support_widget() -> Any:
    """Перевести фокус в открытый виджет: кнопка закрытия доступна всегда.

    Виджет — обычный фиксированный блок, а не Radix-диалог, поэтому фокус не
    переходит сам; лаунчер к тому моменту уже удалён из DOM. Кадр ожидания —
    узел появляется тем же дельта-обновлением, что несёт это событие.
    """
    return rx.call_script(
        "requestAnimationFrame(() => document.querySelector('[data-support-widget] [data-support-close]')?.focus())"
    )


def _focus_support_composer() -> Any:
    """Перевести фокус в поле поддержки с уже подставленным черновиком."""
    return rx.call_script(
        'requestAnimationFrame(() => {'
        "const input = document.querySelector('[data-support-widget] [data-chat-input]');"
        "(input || document.querySelector('[data-support-widget] [data-support-close]'))?.focus();"
        '})'
    )


def _problem_draft(*, run_id: str, status: str, detail: str, route: str, locale: str) -> str:
    """Собрать безопасный черновик обращения: только метаданные запуска.

    Текст не содержит сообщений пользователя и секретов; причина приходит
    уже локализованной подписью каталога, а маршрут — путём текущей страницы.
    """
    lines = [resolve('chat.support.report_intro', locale)]
    if run_id:
        lines.append(
            resolve(
                'chat.support.report_run',
                locale,
                run_id=run_id,
                status=run_status_label(status, locale) if status else '',
            )
        )
    if detail.strip():
        lines.append(resolve('chat.support.report_detail', locale, detail=detail.strip()))
    if route:
        lines.append(resolve('chat.support.report_route', locale, route=route))
    return '\n'.join(lines)


class SupportChatState(ConversationCore, rx.State):
    """Диалог агента поддержки и признак открытого плавающего окна."""

    #: Открыто ли плавающее окно поддержки (desktop-виджет и мобильный вход).
    support_widget_open: bool = False

    @rx.event
    async def start_support(self) -> Any:
        """Открыть чат поддержки в плавающем виджете без автозапуска.

        Пункт запуска — действие, а не раздел: основной чат не сбрасывается и
        не переключается на агента поддержки. Занятый запуск основного чата не
        мешает: у поддержки собственный разговор и собственный запуск. Фокус
        переводится в виджет: лаунчер при открытии исчезает из DOM.
        """
        if self._conversation_id:
            # Тот же support-разговор: возвращаем панель, не начиная новый.
            self.support_widget_open = True
            return _focus_support_widget()
        if self.status in BUSY_STATUSES:
            self._notify(resolve('chat.notice.support_busy', self.locale), 'info')
            return None
        self._reset_view()
        self.selected_agent_id = SUPPORT_AGENT_ID
        self.support_widget_open = True
        user_id = await self._principal()
        if user_id is None:
            return _focus_support_widget()
        self._principal_user_id = user_id
        # Каталог нужен селектору «Параметры» в композере виджета; сбой чтения
        # не мешает открыть окно — `load_model_options` сам оставляет notice.
        await chat_models.load_model_options(self, get_app_container(), user_id=user_id, locale=self.locale)
        return _focus_support_widget()

    @rx.event
    def close_support_widget(self) -> Any:
        """Свернуть плавающий чат поддержки, не удаляя разговор."""
        self.support_widget_open = False
        # Возврат фокуса на вход: виджет — обычный блок, а не Radix-диалог,
        # поэтому фокус не восстанавливается сам; лаунчер появляется в том же
        # дельта-обновлении, поэтому кадр ожидания.
        return rx.call_script("requestAnimationFrame(() => document.querySelector('[data-support-launcher]')?.focus())")

    @rx.event
    async def report_problem(self, run_id: str, status: str = '', detail: str = '') -> Any:
        """Открыть поддержку с готовым черновиком по упавшему запуску.

        Запуск не стартует и сообщение не отправляется: текст остаётся в поле
        ввода поддержки. Занятый support-запуск не сбрасывается — причина
        показывается тем же notice, что и у обычного входа в поддержку.
        """
        if self.status in BUSY_STATUSES:
            self._notify(resolve('chat.notice.support_busy', self.locale), 'info')
            return None
        if not self._conversation_id:
            self._reset_view()
            self.selected_agent_id = SUPPORT_AGENT_ID
            self.support_widget_open = True
            user_id = await self._principal()
            if user_id is not None:
                self._principal_user_id = user_id
                await chat_models.load_model_options(self, get_app_container(), user_id=user_id, locale=self.locale)
        else:
            self.support_widget_open = True
        router = getattr(self, 'router', None)
        route = router_path(router) if router is not None else ''
        self.draft = _problem_draft(
            run_id=str(run_id or '').strip(),
            status=str(status or ''),
            detail=str(detail or ''),
            route=route,
            locale=self.locale,
        )
        chat_drafts.store(self)
        return _focus_support_composer()

    def _reset_after_auth(self) -> None:
        """Сбросить диалог поддержки и закрыть окно при смене пользователя."""
        super()._reset_after_auth()
        self.support_widget_open = False
