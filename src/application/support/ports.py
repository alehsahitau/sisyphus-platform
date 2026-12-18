"""Порты поддержки: подготовка предложения, публикация issue и каталог справки.

Application не знает GitHub, HTTP и файловую систему: адаптер публикует
обращение и читает `docs/user`, а серверный gateway строит текст из уже
проверенной диагностики.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from collections.abc import Mapping

    from src.application.approvals.dto import ProposalDraft

__all__ = [
    'DocsCatalogPort',
    'IssuePublishError',
    'IssuePublisherPort',
    'IssueRef',
    'SupportProposalGatewayPort',
]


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


class DocsCatalogPort(Protocol):
    """Источник пользовательской справки для раздела UI и агента поддержки.

    Подпись кэша отдаётся отдельно от содержимого: прикладной сервис решает,
    обходить ли каталог и читать ли страницу заново, не обращаясь к диску в
    application-слое. Адаптер отвечает за проверку пути и ограничение вывода.
    """

    def tree_signature(self) -> tuple[tuple[str, int, int], ...]:
        """Вернуть подпись версии дерева: относительный путь, mtime_ns и размер."""
        ...

    def scan_documents(self) -> list[dict[str, str]]:
        """Вернуть навигацию `group`, `label`, `path` в порядке показа."""
        ...

    def read_document(self, relative: str) -> tuple[str, str] | None:
        """Прочитать markdown по пути из навигации; `None` — путь отклонён или файл недоступен."""
        ...
