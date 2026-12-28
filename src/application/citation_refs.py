"""Канонические ссылки citations памяти и закрытые лимиты.

Модуль не зависит от фреймворков и UI: только разбор/сборка ref вида
`memory:<path>@rev<N>`, закрытые статусы и пределы полей citation.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.domain.memory_workspace import MemoryPathError, normalize_memory_path

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'CITATION_DETAIL_STATUSES',
    'CITATION_DETAIL_STATUS_CHANGED',
    'CITATION_DETAIL_STATUS_UNAVAILABLE',
    'CITATION_KINDS',
    'CITATION_KIND_MEMORY',
    'CITATION_KIND_PRIORITY',
    'CITATION_STATUSES',
    'CITATION_STATUS_CONFIRMED',
    'MAX_CITATIONS_PER_MESSAGE',
    'MAX_CITATION_CANDIDATES',
    'MAX_CITATION_EXCERPT_CHARS',
    'MAX_CITATION_LABEL_CHARS',
    'MAX_CITATION_REF_CHARS',
    'CitationRef',
    'memory_citation_ref',
    'parse_citation_ref',
    'same_citation_resource',
    'valid_citation_ref',
]

_log = logging.getLogger(__name__)

#: Единственный платформенный источник citation — файл активной ревизии памяти.
CITATION_KIND_MEMORY = 'memory'

#: Закрытый набор источников: новый вид добавляется только с собственным
#: owner-scoped резолвом и без свободного текста в событии.
CITATION_KINDS: frozenset[str] = frozenset({CITATION_KIND_MEMORY})

#: Приоритет при усечении до лимита сообщения: порядок стабилен по появлению.
CITATION_KIND_PRIORITY: Mapping[str, int] = {CITATION_KIND_MEMORY: 0}

CITATION_STATUS_CONFIRMED = 'confirmed'
CITATION_STATUSES: frozenset[str] = frozenset({CITATION_STATUS_CONFIRMED})

CITATION_DETAIL_STATUS_CHANGED = 'changed'
CITATION_DETAIL_STATUS_UNAVAILABLE = 'unavailable'
CITATION_DETAIL_STATUSES: frozenset[str] = CITATION_STATUSES | {
    CITATION_DETAIL_STATUS_CHANGED,
    CITATION_DETAIL_STATUS_UNAVAILABLE,
}

#: Предел citations на одном сообщении: metadata и журнал не растут от серии вызовов.
MAX_CITATIONS_PER_MESSAGE = 8

#: Предел кандидатов в run-scoped ledger до финальной проверки.
MAX_CITATION_CANDIDATES = 32

#: Предел длины канонического ref (memory-путь домена допускает до 512 символов).
MAX_CITATION_REF_CHARS = 640

MAX_CITATION_LABEL_CHARS = 160
MAX_CITATION_EXCERPT_CHARS = 600

_MAX_VERSION = 2_147_483_647
_MEMORY_REF = re.compile(r'^memory:(?P<path>.+)@rev(?P<revision>[1-9][0-9]{0,9})$')


@dataclass(frozen=True, slots=True)
class CitationRef:
    """Разобранная ссылка citation памяти: путь файла и ревизия."""

    kind: str
    raw: str
    base: str
    version: int | None = None
    memory_path: str = ''


def _valid_version(raw: str) -> int | None:
    """Проверить номер ревизии в допустимом диапазоне."""
    version = int(raw)
    return version if 1 <= version <= _MAX_VERSION else None


def _parse_memory_ref(ref: str) -> CitationRef | None:
    match = _MEMORY_REF.fullmatch(ref)
    if match is None:
        return None
    revision = _valid_version(str(match.group('revision')))
    if revision is None:
        return None
    raw_path = str(match.group('path'))
    try:
        path = normalize_memory_path(raw_path)
    except MemoryPathError as exc:
        _log.debug('memory-ref отклонён: недопустимый путь', extra={'error_type': type(exc).__name__})
        return None
    base = f'memory:{path}@rev{revision}'
    if ref != base:
        return None
    return CitationRef(
        kind=CITATION_KIND_MEMORY,
        raw=ref,
        base=base,
        version=revision,
        memory_path=path,
    )


_REF_PARSERS = {CITATION_KIND_MEMORY: _parse_memory_ref}


def parse_citation_ref(kind: str, ref: str) -> CitationRef | None:
    """Разобрать ссылку закрытого вида либо вернуть `None` для невалидной формы."""
    if kind not in CITATION_KINDS or not isinstance(ref, str) or not ref:
        return None
    if ref != ref.strip() or len(ref) > MAX_CITATION_REF_CHARS:
        return None
    parser = _REF_PARSERS.get(kind)
    if parser is None:
        return None
    return parser(ref)


def valid_citation_ref(kind: str, ref: str) -> bool:
    """Проверить закрытый вид и каноническую форму локатора в пределах длины."""
    return parse_citation_ref(kind, ref) is not None


def same_citation_resource(candidate: CitationRef, returned: CitationRef) -> bool:
    """Сверить ресурс кандидата с ответом проверки без подмены пути или ревизии."""
    return candidate.kind == returned.kind and candidate.base == returned.base


def memory_citation_ref(path: str, revision: int) -> str:
    """Собрать канонический ref файла памяти активной ревизии."""
    return f'memory:{path}@rev{revision}'
