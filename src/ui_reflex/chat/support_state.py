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
from src.ui_reflex.chat import models as chat_models
from src.ui_reflex.chat.conversation import BUSY_STATUSES, ConversationCore
from src.ui_reflex.i18n import resolve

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

    def _reset_after_auth(self) -> None:
        """Сбросить диалог поддержки и закрыть окно при смене пользователя."""
        super()._reset_after_auth()
        self.support_widget_open = False
