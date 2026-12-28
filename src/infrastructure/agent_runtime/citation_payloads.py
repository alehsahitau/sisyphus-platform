"""Owner-scoped проверка кандидатов citations перед `message.final`.

Кандидаты приходят только из структурированного успешного результата
`search_memory`. Исполнитель проверяет кандидатов owner-scoped резолвером и
прикрепляет к финальному сообщению только подтверждённые `kind/ref/status`;
проверка идёт одним ограниченным по времени батчем: таймаут или исключение
любого кандидата отменяет весь батч, citations не эмитятся, а лог не содержит
ref, текста и PII.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Protocol

from src.application.citation_refs import parse_citation_ref, same_citation_resource
from src.application.citations import (
    CITATION_KIND_PRIORITY,
    CITATION_STATUSES,
    CITATION_VERIFY_TIMEOUT_SECONDS,
    MAX_CITATION_CANDIDATES,
    MAX_CITATIONS_PER_MESSAGE,
    Citation,
    CitationBatchVerifierPort,
)
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from src.application.citations import CitationCandidate, CitationVerifierPort

__all__ = ['final_citations', 'verified_citations']

_log = get_logger(__name__)


class _CitationAccumulator(Protocol):
    """Минимум накопителя проекции, нужный проверке citations."""

    last_text: str
    streamed_text: str

    def take_citation_candidates(self) -> tuple[CitationCandidate, ...]:
        """Забрать накопленных кандидатов после успешных результатов инструментов."""
        ...


def _ordered(candidates: tuple[CitationCandidate, ...]) -> list[CitationCandidate]:
    """Сначала сильные основания, затем порядок появления: лимит не съедает факты."""
    indexed = list(enumerate(candidates))
    indexed.sort(key=lambda pair: (CITATION_KIND_PRIORITY.get(pair[1].kind, len(CITATION_KIND_PRIORITY)), pair[0]))
    return [candidate for _, candidate in indexed]


def _accepts(candidate: CitationCandidate, citation: object) -> bool:
    """Принять только совпадающий ресурс и допустимый статус."""
    if not isinstance(citation, Citation):
        return False
    if citation.kind != candidate.kind or citation.status not in CITATION_STATUSES:
        return False
    candidate_ref = parse_citation_ref(candidate.kind, candidate.ref)
    returned_ref = parse_citation_ref(citation.kind, citation.ref)
    if candidate_ref is None or returned_ref is None:
        return False
    return same_citation_resource(candidate_ref, returned_ref)


async def final_citations(
    accumulator: _CitationAccumulator,
    verifier: CitationVerifierPort | None,
    run_id: str,
    user_id: str,
) -> tuple[Citation, ...]:
    """Проверить кандидатов только для непустого финального ответа."""
    if not (accumulator.last_text or accumulator.streamed_text).strip():
        return ()
    return await verified_citations(accumulator, verifier, run_id, user_id)


def _log_batch_aborted(*, run_id: str, count: int, reason: str, error_type: str) -> None:
    """Записать отмену батча без ref, текста и PII."""
    _log.warning(
        'проверка citations отменена',
        extra={'run_id': run_id, 'count': count, 'reason': reason, 'error_type': error_type},
    )


def _consider(
    candidate: CitationCandidate,
    citation: Citation | None,
    *,
    run_id: str,
    accepted: list[Citation],
    seen: set[tuple[str, str]],
) -> None:
    """Применить контракт citation и добавить принятую в итог батча."""
    if citation is None:
        _log.warning(
            'citation отклонена: источник не принадлежит пользователю или неактуален',
            extra={'run_id': run_id, 'kind': candidate.kind},
        )
        return
    if not _accepts(candidate, citation):
        _log.warning(
            'citation отклонена: проверка вернула не тот контракт',
            extra={'run_id': run_id, 'kind': candidate.kind, 'error_type': 'InvalidCitation'},
        )
        return
    key = (citation.kind, citation.ref)
    if key in seen:
        return
    seen.add(key)
    accepted.append(citation)


async def _verified_batch(
    verifier: CitationBatchVerifierPort,
    *,
    user_id: str,
    ordered: list[CitationCandidate],
) -> tuple[Citation | None, ...]:
    """Проверить батч одним вызовом; неверная длина результата — сбой батча."""
    raw: object = await verifier.verify_many(user_id=user_id, candidates=tuple(ordered))
    if not isinstance(raw, (list, tuple)) or len(raw) != len(ordered):
        raise ValueError('batch verifier вернул неверное число результатов')
    return tuple(raw)


async def _verify_batch_path(
    verifier: CitationBatchVerifierPort,
    *,
    run_id: str,
    user_id: str,
    ordered: list[CitationCandidate],
) -> list[Citation]:
    """Проверить батч через `verify_many`; любой сбой отменяет весь батч."""
    accepted: list[Citation] = []
    seen: set[tuple[str, str]] = set()
    try:
        async with asyncio.timeout(CITATION_VERIFY_TIMEOUT_SECONDS):
            try:
                results = await _verified_batch(verifier, user_id=user_id, ordered=ordered)
            except Exception as exc:  # noqa: BLE001 - сбой любого кандидата отменяет батч
                _log_batch_aborted(
                    run_id=run_id,
                    count=len(ordered),
                    reason='verify_failed',
                    error_type=type(exc).__name__,
                )
                return []
            for candidate, citation in zip(ordered, results, strict=True):
                if len(accepted) >= MAX_CITATIONS_PER_MESSAGE:
                    break
                _consider(candidate, citation, run_id=run_id, accepted=accepted, seen=seen)
    except TimeoutError:
        _log_batch_aborted(
            run_id=run_id,
            count=len(ordered),
            reason='verify_timeout',
            error_type='TimeoutError',
        )
        return []
    return accepted


async def _verify_sequential_path(
    verifier: CitationVerifierPort,
    *,
    run_id: str,
    user_id: str,
    ordered: list[CitationCandidate],
) -> list[Citation]:
    """Проверить кандидатов серией `verify` для портов без batch-метода."""
    accepted: list[Citation] = []
    seen: set[tuple[str, str]] = set()
    try:
        async with asyncio.timeout(CITATION_VERIFY_TIMEOUT_SECONDS):
            for candidate in ordered:
                if len(accepted) >= MAX_CITATIONS_PER_MESSAGE:
                    break
                try:
                    citation = await verifier.verify(user_id=user_id, candidate=candidate)
                except Exception as exc:  # noqa: BLE001 - сбой любого кандидата отменяет батч
                    _log_batch_aborted(
                        run_id=run_id,
                        count=len(ordered),
                        reason='verify_failed',
                        error_type=type(exc).__name__,
                    )
                    return []
                _consider(candidate, citation, run_id=run_id, accepted=accepted, seen=seen)
    except TimeoutError:
        _log_batch_aborted(
            run_id=run_id,
            count=len(ordered),
            reason='verify_timeout',
            error_type='TimeoutError',
        )
        return []
    return accepted


async def verified_citations(
    accumulator: _CitationAccumulator,
    verifier: CitationVerifierPort | None,
    run_id: str,
    user_id: str,
) -> tuple[Citation, ...]:
    """Проверить накопленных кандидатов и вернуть citations для ответа.

    Без порта проверки citations не эмитятся (`WARNING` без payload/ref/PII).
    Таймаут или исключение любого кандидата отменяет весь батч: частично
    принятые citations не публикуются, а финальный ответ не ломается. Итоговый
    список дедуплицирован и ограничен `MAX_CITATIONS_PER_MESSAGE`.
    """
    candidates = accumulator.take_citation_candidates()
    if not candidates:
        return ()
    if verifier is None:
        _log.warning(
            'citations не проверены: резолвер не подключён',
            extra={'count': len(candidates), 'reason': 'verifier_unavailable'},
        )
        return ()
    ordered = _ordered(candidates)[:MAX_CITATION_CANDIDATES]
    if isinstance(verifier, CitationBatchVerifierPort):
        accepted = await _verify_batch_path(verifier, run_id=run_id, user_id=user_id, ordered=ordered)
    else:
        accepted = await _verify_sequential_path(verifier, run_id=run_id, user_id=user_id, ordered=ordered)
    return tuple(accepted)
