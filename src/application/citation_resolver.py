"""Owner-scoped проверка citations памяти и безопасные детали для Evidence Drawer.

Резолвер заново читает активную ревизию памяти владельца, сверяет путь и
ревизию, применяет fail-closed проверку владельца к полученному снимку и
кэширует чтения только в пределах одного вызова проверки (включая батч
`verify_many`) или деталей.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from src.application.citation_models import Citation, CitationCandidate, CitationDetailView
from src.application.citation_refs import (
    CITATION_DETAIL_STATUS_CHANGED,
    CITATION_DETAIL_STATUS_UNAVAILABLE,
    CITATION_KIND_MEMORY,
    CITATION_KINDS,
    CITATION_STATUS_CONFIRMED,
    CITATION_STATUSES,
    MAX_CITATION_REF_CHARS,
    CitationRef,
    parse_citation_ref,
)
from src.application.citation_text import sanitize_citation_excerpt, sanitize_citation_label
from src.application.errors import InvalidCommandError
from src.application.memory_workspace.dto import CoreMemoryStatus
from src.application.memory_workspace.reading import load_active_memory

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from src.application.memory_workspace.service import MemoryWorkspaceService

__all__ = [
    'CITATION_VERIFY_TIMEOUT_SECONDS',
    'GetCitationDetailQuery',
    'OwnerScopedCitationResolver',
]

#: Общий предел проверки всего батча кандидатов; таймаут не ломает финальный ответ.
CITATION_VERIFY_TIMEOUT_SECONDS = 5.0

_MISSING = object()


def _int_value(raw: object, *, default: int = 0) -> int:
    if isinstance(raw, bool):
        return default
    return raw if isinstance(raw, int) else default


def _owned(obj: object, owner: str) -> bool:
    """Fail-closed проверка владельца: объект с `user_id` обязан совпасть с owner.

    Если порт вернул объект без поля владельца, границей считается сам
    owner-scoped метод порта.
    """
    if obj is None:
        return False
    value = getattr(obj, 'user_id', _MISSING)
    if value is _MISSING:
        return True
    return isinstance(value, str) and value == owner


class _VerifyCache:
    """Эфемерный request-scoped кэш чтений на один вызов проверки (батча) или деталей."""

    __slots__ = ('_values',)

    def __init__(self) -> None:
        self._values: dict[tuple[object, ...], object] = {}

    async def fetch(self, key: tuple[object, ...], loader: Callable[[], Awaitable[Any]]) -> Any:
        """Вернуть закэшированное значение либо выполнить загрузчик один раз."""
        if key in self._values:
            return self._values[key]
        value = await loader()
        self._values[key] = value
        return value


class OwnerScopedCitationResolver:
    """Разрешать citations только в актуальной owner-scoped памяти.

    Общий резолвер для producer-проверки (`CitationVerifierPort`) и
    owner-scoped запроса деталей: статус считается по фактическому снимку
    активной ревизии и пути файла, а не по строке из результата инструмента.
    """

    def __init__(self, *, file_memory: MemoryWorkspaceService | None = None) -> None:
        """Сохранить owner-scoped сервис файловой памяти."""
        self._file_memory = file_memory

    async def verify(self, *, user_id: str, candidate: CitationCandidate) -> Citation | None:
        """Проверить кандидата и вернуть каноническую citation либо `None`."""
        owner = user_id.strip() if isinstance(user_id, str) else ''
        if not owner or not isinstance(candidate, CitationCandidate):
            return None
        return await self._verify_candidate(owner, candidate, _VerifyCache())

    async def verify_many(
        self,
        *,
        user_id: str,
        candidates: Sequence[CitationCandidate],
    ) -> tuple[Citation | None, ...]:
        """Проверить батч кандидатов с общим кэшем чтений на весь вызов.

        Результат соответствует порядку кандидатов; исключение любого
        кандидата прерывает батч и пробрасывается вызывающему.
        """
        owner = user_id.strip() if isinstance(user_id, str) else ''
        items = tuple(candidates)
        if not owner:
            return tuple(None for _ in items)
        cache = _VerifyCache()
        results: list[Citation | None] = []
        for candidate in items:
            if not isinstance(candidate, CitationCandidate):
                results.append(None)
                continue
            results.append(await self._verify_candidate(owner, candidate, cache))
        return tuple(results)

    async def _verify_candidate(
        self,
        owner: str,
        candidate: CitationCandidate,
        cache: _VerifyCache,
    ) -> Citation | None:
        target = parse_citation_ref(candidate.kind, candidate.ref)
        if target is None:
            return None
        detail = await self._memory_detail(owner, target, cache)
        if detail.status not in CITATION_STATUSES:
            return None
        return Citation(kind=candidate.kind, ref=detail.ref, status=detail.status)

    async def resolve_detail(self, *, user_id: str, kind: str, ref: str) -> CitationDetailView:
        """Вернуть безопасную карточку источника; чужое/отсутствующее — `unavailable`."""
        owner = user_id.strip() if isinstance(user_id, str) else ''
        raw_kind = kind.strip() if isinstance(kind, str) else ''
        raw_ref = ref.strip() if isinstance(ref, str) else ''
        target = parse_citation_ref(raw_kind, raw_ref) if owner else None
        if not owner or target is None:
            safe_kind = raw_kind if raw_kind in CITATION_KINDS else ''
            safe_ref = raw_ref if len(raw_ref) <= MAX_CITATION_REF_CHARS else ''
            return CitationDetailView(kind=safe_kind, ref=safe_ref, status=CITATION_DETAIL_STATUS_UNAVAILABLE)
        cache = _VerifyCache()
        return await self._memory_detail(owner, target, cache)

    @staticmethod
    def _unavailable(kind: str, ref: str) -> CitationDetailView:
        return CitationDetailView(kind=kind, ref=ref, status=CITATION_DETAIL_STATUS_UNAVAILABLE)

    async def _memory_detail(self, owner: str, target: CitationRef, cache: _VerifyCache) -> CitationDetailView:
        service = self._file_memory
        if service is None:
            return self._unavailable(CITATION_KIND_MEMORY, target.raw)
        active = await cache.fetch(('memory', owner), lambda: load_active_memory(service, owner))
        snapshot = getattr(active, 'snapshot', None)
        core = getattr(active, 'core', None)
        if (
            getattr(active, 'status', None) != CoreMemoryStatus.OK
            or snapshot is None
            or not _owned(snapshot, owner)
            or (core is not None and not _owned(core, owner))
        ):
            return self._unavailable(CITATION_KIND_MEMORY, target.raw)
        path = target.memory_path
        revision = target.version or 0
        label = sanitize_citation_label(path, kind=CITATION_KIND_MEMORY)
        current_revision = _int_value(getattr(snapshot, 'revision', 0))
        if current_revision <= 0:
            return self._unavailable(CITATION_KIND_MEMORY, target.raw)
        if current_revision != revision:
            return CitationDetailView(
                kind=CITATION_KIND_MEMORY,
                ref=target.base,
                status=CITATION_DETAIL_STATUS_CHANGED,
                label=label,
            )
        files = getattr(snapshot, 'files', None)
        text = files.get(path) if isinstance(files, Mapping) else None
        if not isinstance(text, str):
            return self._unavailable(CITATION_KIND_MEMORY, target.raw)
        excerpt, truncated = sanitize_citation_excerpt(text, kind=CITATION_KIND_MEMORY)
        return CitationDetailView(
            kind=CITATION_KIND_MEMORY,
            ref=target.base,
            status=CITATION_STATUS_CONFIRMED,
            label=label,
            excerpt=excerpt,
            truncated=truncated,
        )


class GetCitationDetailQuery:
    """Owner-scoped детали источника citation для Evidence Drawer.

    Возвращает карточку только из актуальной памяти владельца; чужой,
    отсутствующий и неподдерживаемый ref дают единый `unavailable` без
    раскрытия существования. Текст источника в событие и metadata не попадает.
    """

    def __init__(self, *, resolver: OwnerScopedCitationResolver) -> None:
        """Сохранить owner-scoped резолвер источников."""
        self._resolver = resolver

    async def execute(self, *, user_id: str, kind: str, ref: str) -> CitationDetailView:
        """Вернуть безопасную карточку источника citation.

        Raises:
            InvalidCommandError: Пустой `user_id` (нарушение principal-границы).
        """
        if not isinstance(user_id, str) or not user_id.strip():
            raise InvalidCommandError('Не указан пользователь для чтения источника.')
        return await self._resolver.resolve_detail(user_id=user_id.strip(), kind=kind, ref=ref)
