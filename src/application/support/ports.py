"""Порты поддержки: подготовка предложения и публикация issue.

Application не знает GitHub и HTTP: адаптер публикует обращение, а серверный
gateway строит текст из уже проверенной диагностики.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.application.approvals.dto import ProposalDraft

__all__ = ['IssuePublishError', 'IssuePublisherPort', 'IssueRef', 'SupportProposalGatewayPort']


@dataclass(frozen=True, slots=True)
class IssueRef:
    """Ссылка на созданный issue."""

    number: int
    url: str


class IssuePublishError(Exception):
    """Типизированный отказ публикации обращения."""

    def __init__(self, *, code: str, message: str, retryable: bool = False) -> None:
        """Сохранить код, безопасное сообщение и признак повтора."""
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


class IssuePublisherPort(Protocol):
    """Внешний получатель обращения; единственное место записи поддержки."""

    async def create_issue(self, *, title: str, body: str, labels: tuple[str, ...]) -> IssueRef:
        """Создать issue и вернуть ссылку.

        Raises:
            IssuePublishError: Типизированный отказ; `unknown_outcome` означает,
                что issue мог быть создан и повтор опасен.
        """
        ...

    async def find_issue(self, *, marker: str) -> IssueRef | None:
        """Найти issue по маркеру в теле для сверки неизвестного исхода."""
        ...


class SupportProposalGatewayPort(Protocol):
    """Серверный построитель черновика обращения из аргументов tool call."""

    async def build_support_issue(self, *, user_id: str, args: Mapping[str, object]) -> ProposalDraft | None:
        """Вернуть черновик обращения либо `None`, если запуск не найден."""
        ...
