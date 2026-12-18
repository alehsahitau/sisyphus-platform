"""Состояние раздела «Токены CLI» в настройках.

Публичные поля — только JSON-примитивы: строки списка, флаги и сообщение.
Сырой токен — единственное исключение из правила «секрет не в публичном
состоянии»: он показывается один раз и гасится `dismiss`, уходом из раздела или
сбросом principal. Логика живёт в `sections/tokens.py`, здесь только события.
"""

from __future__ import annotations

from typing import Any

import reflex as rx

from src.application.identity.user_locale import DEFAULT_LOCALE
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.workspace.sections import tokens as tokens_section
from src.ui_reflex.workspace.support import ensure_principal

__all__ = ['CliTokensState']

_log = get_logger(__name__)


class CliTokensState(rx.State):
    """CLI-токены владельца: список, одноразовый показ и отзыв."""

    #: Язык интерфейса из подтверждённой сессии — зеркало для read-моделей.
    locale: str = DEFAULT_LOCALE
    #: Строки списка: метаданные и готовые подписи, без токена и хеша.
    cli_tokens: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    #: Сырой токен показывается один раз; пустая строка — панель скрыта.
    new_cli_token: str = ''
    cli_tokens_notice: str = ''
    cli_tokens_notice_kind: str = 'info'
    #: Предел активных токенов достигнут: форма создания скрыта.
    cli_tokens_limit_reached: bool = False

    @rx.var
    def has_cli_tokens(self) -> bool:
        """Есть ли строки списка: пустой список показывает следующий шаг."""
        return bool(self.cli_tokens)

    async def load_section_data(self, container: Any, *, user_id: str, keep_notice: bool = False) -> None:
        """Plain-метод для оркестратора `_load_section('settings')`."""
        await tokens_section.load_tokens(self, container, user_id=user_id, keep_notice=keep_notice)

    def reset_content(self) -> None:
        """Убрать список и одноразовый показ при смене/утрате principal."""
        self.locale = DEFAULT_LOCALE
        self.cli_tokens = []
        self.new_cli_token = ''
        self.cli_tokens_notice = ''
        self.cli_tokens_notice_kind = 'info'
        self.cli_tokens_limit_reached = False

    def clear_notice(self) -> None:
        """Уход из раздела не показывает прошлое сообщение и не держит credential."""
        self.cli_tokens_notice = ''
        self.cli_tokens_notice_kind = 'info'
        self.new_cli_token = ''

    @rx.event
    def dismiss_new_token(self) -> None:
        """Скрыть выданный токен: повторно он не показывается."""
        self.new_cli_token = ''

    @rx.event
    async def create_cli_token(self, form_data: dict[str, str] | None = None) -> None:
        """Создать токен через сценарий и раскрыть значение один раз."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        container = get_app_container()
        await tokens_section.create_token(
            self,
            container,
            user_id=user_id,
            form_data=form_data,
            reload=self._reload(container, user_id),
        )

    @rx.event
    async def revoke_cli_token(self, token_id: str) -> None:
        """Отозвать токен после подтверждения в диалоге."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        container = get_app_container()
        await tokens_section.revoke_token(
            self,
            container,
            user_id=user_id,
            token_id=token_id,
            reload=self._reload(container, user_id),
        )

    def _reload(self, container: Any, user_id: str) -> Any:
        """Перечитать список, сохранив сообщение о только что выполненном действии."""

        async def _run() -> None:
            await self.load_section_data(container, user_id=user_id, keep_notice=True)

        return _run
