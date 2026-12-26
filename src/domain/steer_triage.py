"""Триаж сообщений активного запуска: дополнение к задаче или отдельная ветка.

Модель чистая: значения, пороги и хелперы без состояния, БД и рантайма.
Предложение ветки живёт до явного решения владельца и никогда не запускает
ветку автоматически; при любом сомнении сообщение остаётся дополнением.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

__all__ = [
    'MAX_STEER_PROPOSAL_PREVIEW_CHARS',
    'STEER_ACTIVE_PROMPT_MAX_CHARS',
    'STEER_MESSAGE_MAX_CHARS',
    'STEER_TRUNCATION_MARKER',
    'SteerBranchProposal',
    'SteerBranchProposalStatus',
    'SteerTriageClassification',
    'SteerTriageOutcome',
    'steer_content_fingerprint',
    'steer_proposal_preview',
    'truncate_for_classifier',
]

#: Предел текста активного запроса, который видит классификатор.
STEER_ACTIVE_PROMPT_MAX_CHARS = 2000

#: Предел нового сообщения пользователя, которое видит классификатор.
STEER_MESSAGE_MAX_CHARS = 4000

#: Явный маркер обрезки: модель не должна принимать усечённый текст за полный.
STEER_TRUNCATION_MARKER = '… [truncated]'

#: Предел предпросмотра карточки предложения ветки.
MAX_STEER_PROPOSAL_PREVIEW_CHARS = 280


class SteerTriageOutcome(StrEnum):
    """Итог триажа сообщения активного запуска."""

    ADDITIVE_HINT = 'additive_hint'
    SIDE_BRANCH = 'side_branch'


class SteerBranchProposalStatus(StrEnum):
    """Жизненный цикл предложения отдельной ветки."""

    PENDING = 'pending'
    ACCEPTED = 'accepted'
    ENQUEUED = 'enqueued'
    DISMISSED = 'dismissed'
    EXPIRED = 'expired'


@dataclass(frozen=True, slots=True)
class SteerTriageClassification:
    """Структурный результат классификатора без текста сообщений.

    Attributes:
        outcome: Решение триажа; по умолчанию `ADDITIVE_HINT`.
        confidence: Уверенность классификатора в `[0, 1]` либо `None`.
        fallback: `True`, если решение — деградация к прежнему поведению.
        reason: Машинная причина решения без пользовательского текста.
        backend: Имя backend'а decision models.
        duration_ms: Длительность вызова, миллисекунды.
        error_type: Тип сбоя провайдера без сообщения.
    """

    outcome: SteerTriageOutcome = SteerTriageOutcome.ADDITIVE_HINT
    confidence: float | None = None
    fallback: bool = True
    reason: str = ''
    backend: str = ''
    duration_ms: float = 0.0
    error_type: str | None = None


@dataclass(frozen=True, slots=True)
class SteerBranchProposal:
    """Durable-предложение открыть отдельную ветку по сообщению запуска.

    Attributes:
        proposal_id: Идентификатор предложения.
        user_id: Владелец запуска и предложения.
        conversation_id: Исходный разговор.
        run_id: Активный запуск, к которому пришло сообщение.
        content: Исходный текст до решения; после решения очищается.
        idempotency_key: Ключ идемпотентности постановки.
        content_fingerprint: SHA-256 нормализованного текста.
        status: Статус предложения.
        resolved_conversation_id: Созданный разговор ветки при `accepted`.
        resolved_run_id: Созданный запуск ветки при `accepted`.
        resolved_message_id: Поставленное сообщение при `enqueued`.
        created_at: Время создания предложения.
        updated_at: Время последнего изменения.
        decided_at: Время решения или истечения срока.
    """

    proposal_id: str
    user_id: str
    conversation_id: str
    run_id: str
    content: str
    idempotency_key: str
    content_fingerprint: str
    status: SteerBranchProposalStatus = SteerBranchProposalStatus.PENDING
    resolved_conversation_id: str | None = None
    resolved_run_id: str | None = None
    resolved_message_id: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    decided_at: datetime | None = None


def steer_content_fingerprint(content: str) -> str:
    """Вернуть SHA-256 нормализованного текста сообщения триажа."""
    return hashlib.sha256(content.strip().encode('utf-8')).hexdigest()


def truncate_for_classifier(text: str, limit: int) -> str:
    """Ограничить текст для состояния классификатора с явным маркером."""
    cleaned = text.strip()
    if limit < 1:
        return ''
    if len(cleaned) <= limit:
        return cleaned
    return f'{cleaned[:limit].rstrip()}{STEER_TRUNCATION_MARKER}'


def steer_proposal_preview(content: str, limit: int = MAX_STEER_PROPOSAL_PREVIEW_CHARS) -> str:
    """Сжать пробелы и ограничить предпросмотр карточки без полного текста."""
    collapsed = ' '.join(content.split())
    if limit < 1:
        return ''
    if len(collapsed) <= limit:
        return collapsed
    return f'{collapsed[:limit].rstrip()}…'
