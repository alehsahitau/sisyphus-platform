"""Закрытые DTO и порты проверки citations без привязки к резолверу.

Модуль не импортирует фреймворки и UI: только форма данных события,
metadata, owner-scoped карточки Evidence Drawer для источника памяти.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    'Citation',
    'CitationBatchVerifierPort',
    'CitationCandidate',
    'CitationDetailView',
    'CitationVerifierPort',
]


@dataclass(frozen=True, slots=True)
class CitationCandidate:
    """Кандидат ссылки из успешного результата allowlist-инструмента.

    Attributes:
        kind: Вид источника из закрытого каталога.
        ref: Канонический локатор источника.
    """

    kind: str
    ref: str


@dataclass(frozen=True, slots=True)
class Citation:
    """Проверенная citation сообщения без пользовательского текста.

    Attributes:
        kind: Вид источника из закрытого каталога.
        ref: Канонический локатор источника с ревизией.
        status: Операционная категория `confirmed`.
    """

    kind: str
    ref: str
    status: str

    def to_payload(self) -> dict[str, str]:
        """Вернуть payload события `message.final.citations`."""
        return {'kind': self.kind, 'ref': self.ref, 'status': self.status}

    def to_metadata(self) -> dict[str, str]:
        """Вернуть запись для `app.messages.metadata.citations`."""
        return {'kind': self.kind, 'ref': self.ref, 'status': self.status}


@dataclass(frozen=True, slots=True)
class CitationDetailView:
    """Безопасная owner-scoped карточка источника для Evidence Drawer.

    `status` — `confirmed|changed|unavailable`: `changed` честно сообщает,
    что ревизия основания изменилась, `unavailable` — что источник отсутствует,
    чужой или недоступен без раскрытия причины. `excerpt` ограничен и
    санитизирован, `truncated` сообщает об обрезке.
    """

    kind: str
    ref: str
    status: str
    label: str = ''
    excerpt: str = ''
    truncated: bool = False


@runtime_checkable
class CitationVerifierPort(Protocol):
    """Owner-scoped проверка кандидата citation перед прикреплением к ответу."""

    async def verify(self, *, user_id: str, candidate: CitationCandidate) -> Citation | None:
        """Вернуть подтверждённую citation владельца либо `None` (чужое/устаревшее)."""
        ...


@runtime_checkable
class CitationBatchVerifierPort(CitationVerifierPort, Protocol):
    """Owner-scoped проверка батча citations с общим кэшем чтений на вызов.

    `verify_many` возвращает результат на каждого кандидата в переданном
    порядке; исключение любого кандидата отменяет весь батч.
    """

    async def verify_many(
        self,
        *,
        user_id: str,
        candidates: Sequence[CitationCandidate],
    ) -> tuple[Citation | None, ...]:
        """Вернуть citations владельца для кандидатов в исходном порядке."""
        ...
