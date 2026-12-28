"""Формы HITL-решения в чате: причина отказа и заметки квитанций.

Mixin диалога вынесен из `conversation.py` ради лимита размера модуля: поля и
события копируются `ChatState` и `SupportChatState`, как у остальных mixin'ов.
Валидация и решение не доверяют клиенту — итоговую проверку делает сервер.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import reflex as rx

from src.application.approvals.limits import MAX_DECISION_COMMENT_CHARS
from src.ui_reflex.blocks.proposals import (
    approval_reject_close_script,
    approval_reject_open_script,
    validate_decision_comment,
)
from src.ui_reflex.i18n import resolve

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

__all__ = ['ApprovalFormsMixin', 'approval_note', 'decision_note']


def decision_note(decision: Any) -> dict[str, str] | None:
    """Собрать owner-scoped причину отказа для квитанции без текста в логах."""
    if decision is None:
        return None
    decision_value = str(getattr(decision, 'decision', '') or '')
    comment = str(getattr(decision, 'comment', '') or '') if decision_value == 'reject' else ''
    return {'comment': comment}


def approval_note(result: Any) -> dict[str, str] | None:
    """Собрать подробность решения из результата use case для квитанции."""
    return decision_note(getattr(result, 'decision', None))


class ApprovalFormsMixin(rx.State, mixin=True):
    """Состояние формы причины отказа HITL в чате и заметок квитанций."""

    if TYPE_CHECKING:
        locale: str
        deciding: bool
        approvals: list[dict[str, str]]

        def _decide_impl(
            self,
            proposal_id: str,
            decision: str,
            *,
            comment: str = '',
        ) -> AsyncIterator[Any]: ...

    #: Открытая форма причины отказа и её черновик.
    approval_reject_id: str = ''
    approval_reject_comment: str = ''
    approval_reject_error: str = ''
    #: Owner-scoped подробности решений по `proposal_id` для квитанций.
    _approval_notes: dict[str, dict[str, str]] = {}  # noqa: RUF012 - backend-переменная

    def clear_approval_reject(self) -> None:
        """Закрыть форму причины отказа и забыть её черновик/ошибку."""
        self.approval_reject_id = ''
        self.approval_reject_comment = ''
        self.approval_reject_error = ''

    def clear_approval_forms(self) -> None:
        """Закрыть форму решения после успешного ответа сервера."""
        self.clear_approval_reject()

    def reset_approval_forms(self) -> None:
        """Сбросить формы и заметки квитанций при смене разговора/пользователя."""
        self.clear_approval_forms()
        self._approval_notes = {}

    def record_approval_note(self, proposal_id: str, result: Any) -> None:
        """Запомнить причину отказа для квитанции текущей сессии."""
        note = approval_note(result)
        if note is None:
            return
        self._approval_notes = {**self._approval_notes, proposal_id: note}

    def drop_resolved_approval_forms(self) -> None:
        """Закрыть форму, если её карточка уже исчезла из списка ожидающих."""
        active = {str(item.get('proposal_id') or '') for item in self.approvals if isinstance(item, dict)}
        if self.approval_reject_id and self.approval_reject_id not in active:
            self.clear_approval_reject()

    @rx.event
    async def decide(self, proposal_id: str, decision: str) -> Any:
        """Применить решение HITL и (когда batch решён) возобновить граф."""
        if self.deciding:
            # Повторный клик по карточке не должен отправлять второе решение.
            return
        self.deciding = True
        try:
            async for event in self._decide_impl(proposal_id, decision):
                yield event
        finally:
            self.deciding = False

    @rx.event
    def open_approval_reject(self, proposal_id: str) -> Any:
        """Раскрыть подтверждение отказа с полем причины рядом с карточкой."""
        if self.deciding or not proposal_id:
            return None
        self.approval_reject_id = proposal_id
        self.approval_reject_comment = ''
        self.approval_reject_error = ''
        return approval_reject_open_script(proposal_id)

    @rx.event
    def set_approval_reject_comment(self, value: str) -> None:
        """Обновить причину отказа и снять прошлую ошибку поля."""
        self.approval_reject_comment = value
        if self.approval_reject_error:
            self.approval_reject_error = ''

    @rx.event
    def cancel_approval_reject(self) -> Any:
        """Закрыть подтверждение отказа без решения и вернуть фокус на триггер."""
        proposal_id = self.approval_reject_id
        self.clear_approval_reject()
        return approval_reject_close_script(proposal_id)

    @rx.event
    async def submit_approval_reject(self, proposal_id: str) -> Any:
        """Проверить необязательную причину и отправить reject."""
        if self.deciding or not proposal_id or proposal_id != self.approval_reject_id:
            return
        cleaned, error_key = validate_decision_comment(self.approval_reject_comment)
        if error_key:
            self.approval_reject_error = resolve(error_key, self.locale, limit=MAX_DECISION_COMMENT_CHARS)
            return
        self.approval_reject_error = ''
        self.deciding = True
        try:
            async for event in self._decide_impl_rejected(proposal_id, cleaned):
                yield event
        finally:
            self.deciding = False

    async def _decide_impl_rejected(self, proposal_id: str, comment: str) -> AsyncIterator[Any]:
        """Делегировать reject с причиной общему телу решения диалога."""
        async for event in self._decide_impl(
            proposal_id,
            'reject',
            comment=comment,
        ):
            yield event
