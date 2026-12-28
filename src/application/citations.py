"""Citations ответа ассистента: контракт, ledger-кандидаты и owner-scoped детали.

Producer — только сервер: кандидаты извлекаются из структурированного
успешного результата `search_memory`, а не из текста или аргументов модели.
В событии `message.final` и `app.messages.metadata.citations` живут только
`kind`, канонический `ref` и статус `confirmed`; текст источника и PII
остаются за owner-scoped запросом деталей с повторной проверкой владельца,
активной ревизии памяти и пути файла.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

from src.application.citation_models import (
    Citation,
    CitationBatchVerifierPort,
    CitationCandidate,
    CitationDetailView,
    CitationVerifierPort,
)
from src.application.citation_refs import (
    CITATION_DETAIL_STATUS_CHANGED,
    CITATION_DETAIL_STATUS_UNAVAILABLE,
    CITATION_DETAIL_STATUSES,
    CITATION_KIND_MEMORY,
    CITATION_KIND_PRIORITY,
    CITATION_KINDS,
    CITATION_STATUS_CONFIRMED,
    CITATION_STATUSES,
    MAX_CITATION_CANDIDATES,
    MAX_CITATION_EXCERPT_CHARS,
    MAX_CITATION_LABEL_CHARS,
    MAX_CITATION_REF_CHARS,
    MAX_CITATIONS_PER_MESSAGE,
    memory_citation_ref,
    parse_citation_ref,
    valid_citation_ref,
)
from src.application.citation_resolver import (
    CITATION_VERIFY_TIMEOUT_SECONDS,
    GetCitationDetailQuery,
    OwnerScopedCitationResolver,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    'CITATION_DETAIL_STATUSES',
    'CITATION_DETAIL_STATUS_CHANGED',
    'CITATION_DETAIL_STATUS_UNAVAILABLE',
    'CITATION_KINDS',
    'CITATION_KIND_MEMORY',
    'CITATION_KIND_PRIORITY',
    'CITATION_STATUSES',
    'CITATION_STATUS_CONFIRMED',
    'CITATION_TOOLS',
    'CITATION_VERIFY_TIMEOUT_SECONDS',
    'MAX_CITATIONS_PER_MESSAGE',
    'MAX_CITATION_CANDIDATES',
    'MAX_CITATION_EXCERPT_CHARS',
    'MAX_CITATION_LABEL_CHARS',
    'MAX_CITATION_REF_CHARS',
    'Citation',
    'CitationBatchVerifierPort',
    'CitationCandidate',
    'CitationDetailView',
    'CitationVerifierPort',
    'GetCitationDetailQuery',
    'OwnerScopedCitationResolver',
    'citation_candidates_from_tool_result',
    'citation_from_payload',
    'citations_from_message_final',
    'citations_from_metadata',
    'citations_from_payloads',
    'memory_citation_ref',
    'message_metadata_with_citations',
    'parse_citation_ref',
    'valid_citation_ref',
]

#: Инструменты, чей успешный структурированный результат содержит локаторы
#: источников. Остальные результаты кандидатов не порождают.
CITATION_TOOLS: frozenset[str] = frozenset({'search_memory'})

_CITATION_KEYS: frozenset[str] = frozenset({'kind', 'ref', 'status'})
_MAX_VERSION = 2_147_483_647


def citation_from_payload(payload: object) -> Citation | None:
    """Строго провалидировать одну citation из payload или metadata.

    Лишние поля отклоняются: произвольный текст не может проехать в событие
    или metadata под видом citation. Неканонический ref отклоняется.
    """
    if not isinstance(payload, Mapping) or set(payload) != _CITATION_KEYS:
        return None
    raw_kind = payload.get('kind')
    raw_ref = payload.get('ref')
    raw_status = payload.get('status')
    if not isinstance(raw_kind, str) or not isinstance(raw_ref, str) or not isinstance(raw_status, str):
        return None
    kind = raw_kind.strip()
    ref = raw_ref.strip()
    status = raw_status.strip()
    if kind not in CITATION_KINDS or status not in CITATION_STATUSES or not valid_citation_ref(kind, ref):
        return None
    return Citation(kind=kind, ref=ref, status=status)


def _dedupe_citations(items: Iterable[object]) -> tuple[Citation, ...]:
    unique: list[Citation] = []
    seen: set[tuple[str, str]] = set()
    for item in items:
        citation = citation_from_payload(item)
        if citation is None:
            continue
        key = (citation.kind, citation.ref)
        if key in seen:
            continue
        seen.add(key)
        unique.append(citation)
        if len(unique) >= MAX_CITATIONS_PER_MESSAGE:
            break
    return tuple(unique)


def citations_from_payloads(raw: object) -> tuple[Citation, ...]:
    """Разобрать список citation из payload/metadata, отбрасывая битые записи."""
    if not isinstance(raw, (list, tuple)):
        return ()
    return _dedupe_citations(raw)


def citations_from_message_final(payload: object) -> tuple[Citation, ...]:
    """Вернуть проверенные citations из payload `message.final` (пусто — нет)."""
    if not isinstance(payload, Mapping):
        return ()
    return citations_from_payloads(payload.get('citations'))


def citations_from_metadata(metadata: object) -> tuple[Citation, ...]:
    """Вернуть проверенные `metadata.citations` сообщения в пределах лимита."""
    if not isinstance(metadata, Mapping):
        return ()
    return citations_from_payloads(metadata.get('citations'))


def message_metadata_with_citations(citations: Iterable[Citation]) -> dict[str, object]:
    """Собрать metadata сообщения с `citations` (пусто — `{}`)."""
    unique = _dedupe_citations(citation.to_metadata() for citation in citations)
    if not unique:
        return {}
    return {'citations': [citation.to_metadata() for citation in unique]}


def _candidate(kind: str, ref: str) -> CitationCandidate | None:
    if kind not in CITATION_KINDS or not valid_citation_ref(kind, ref):
        return None
    return CitationCandidate(kind=kind, ref=ref)


def _dedupe_candidates(items: Iterable[CitationCandidate | None]) -> tuple[CitationCandidate, ...]:
    unique: list[CitationCandidate] = []
    seen: set[tuple[str, str]] = set()
    for candidate in items:
        if candidate is None:
            continue
        key = (candidate.kind, candidate.ref)
        if key in seen:
            continue
        seen.add(key)
        unique.append(candidate)
        if len(unique) >= MAX_CITATION_CANDIDATES:
            break
    return tuple(unique)


def _mapping_items(value: object) -> tuple[Mapping[str, object], ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    items: list[Mapping[str, object]] = []
    for item in value:
        if isinstance(item, Mapping):
            items.append({str(key): raw for key, raw in item.items()})
    return tuple(items)


def _candidates_from_search_memory(data: Mapping[str, object]) -> tuple[CitationCandidate, ...]:
    candidates: list[CitationCandidate | None] = []
    for item in _mapping_items(data.get('items')):
        locator = item.get('locator')
        candidate = _candidate(CITATION_KIND_MEMORY, locator.strip()) if isinstance(locator, str) else None
        if candidate is None:
            path = item.get('path')
            revision = item.get('revision')
            if (
                isinstance(path, str)
                and not isinstance(revision, bool)
                and isinstance(revision, int)
                and 1 <= revision <= _MAX_VERSION
            ):
                candidate = _candidate(CITATION_KIND_MEMORY, memory_citation_ref(path.strip(), revision))
        candidates.append(candidate)
    return _dedupe_candidates(candidates)


_TOOL_CANDIDATE_EXTRACTORS = {'search_memory': _candidates_from_search_memory}


def citation_candidates_from_tool_result(
    *,
    tool: str,
    envelope: Mapping[str, object] | None,
) -> tuple[CitationCandidate, ...]:
    """Извлечь кандидатов citation только из успешного allowlist-результата.

    Ошибки, pending/отклонение и инструменты вне allowlist кандидатов не дают;
    текст и аргументы модели не читаются. Формат ref проверяется сразу, чужие и
    несуществующие источники отсекает owner-scoped проверка исполнителя.
    """
    if tool not in CITATION_TOOLS or not isinstance(envelope, Mapping):
        return ()
    if str(envelope.get('status') or '') != 'ok' or str(envelope.get('error_code') or ''):
        return ()
    data = envelope.get('data')
    if not isinstance(data, Mapping):
        return ()
    extractor = _TOOL_CANDIDATE_EXTRACTORS.get(tool)
    return extractor(data) if extractor is not None else ()
