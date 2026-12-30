"""DTO-сериализаторы `/api/v1`: allow-list полей и ISO-время с offset.

Функции не проверяют доступ: владелец уже проверен сценарием/read-моделью.
`user_id`, `thread_id`, секреты, lease и ключи идемпотентности наружу не идут.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from src.ui_reflex.projection import background_task_row

if TYPE_CHECKING:
    from src.application.approvals.dto import Proposal
    from src.application.citations import CitationDetailView
    from src.application.conversations.dto import (
        ConversationForkView,
        ConversationRecord,
        ConversationState,
        ConversationSummary,
        MessageRecord,
    )
    from src.application.runs.dto import RunEventRecord, RunRecord
    from src.application.shared.dto import AuthenticatedSessionDTO
    from src.application.subagent_tasks.dto import SubagentTaskView

__all__ = [
    'iso_datetime',
    'serialize_background_task',
    'serialize_citation_detail',
    'serialize_conversation',
    'serialize_conversation_fork',
    'serialize_conversation_summary',
    'serialize_event',
    'serialize_me',
    'serialize_message',
    'serialize_proposal',
    'serialize_run',
    'serialize_state',
]

#: Версия wire-контракта; меняется только вместе с ломающим изменением DTO.
API_VERSION = 'v1'


def iso_datetime(value: datetime | None) -> str | None:
    """ISO 8601 с offset; naive-время из тестовых адаптеров трактуется как UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.isoformat()


def _value(raw: object) -> object:
    """Развернуть StrEnum в строку, не трогая обычные значения."""
    return getattr(raw, 'value', raw)


def serialize_run(record: RunRecord) -> dict[str, Any]:
    """Run-объект по allow-list W2/W4/W5."""
    return {
        'run_id': record.run_id,
        'conversation_id': record.conversation_id,
        'status': _value(record.status),
        'agent_id': record.agent_id,
        'provider': record.provider,
        'model': record.model,
        'created_at': iso_datetime(record.created_at),
        'updated_at': iso_datetime(record.updated_at),
        'started_at': iso_datetime(record.started_at),
        'finished_at': iso_datetime(record.finished_at),
        'error_code': record.error_code,
        'error_message': record.error_message,
        'cancel_requested_at': iso_datetime(record.cancel_requested_at),
        'required_credentials': list(record.required_credentials),
    }


def serialize_proposal(proposal: Proposal) -> dict[str, Any]:
    """Proposal-объект без владельца и служебных полей batch'а."""
    return {
        'proposal_id': proposal.proposal_id,
        'run_id': proposal.run_id,
        'conversation_id': proposal.conversation_id,
        'section': proposal.section,
        'before_text': proposal.before_text,
        'after_text': proposal.after_text,
        'rationale': proposal.rationale,
        'base_version': proposal.base_version,
        'proposal_hash': proposal.proposal_hash,
        'status': _value(proposal.status),
        'origin_subagent': proposal.origin_subagent,
        'evidence': dict(proposal.evidence),
    }


def serialize_event(record: RunEventRecord, *, conversation_id: str) -> dict[str, Any]:
    """Событие в форме `EventEnvelope.to_dict` без переупаковки payload."""
    return {
        'schema_version': record.schema_version,
        'event_id': record.event_id,
        'run_id': record.run_id,
        'conversation_id': conversation_id,
        'seq': record.seq,
        'kind': str(record.kind),
        'payload': dict(record.payload),
    }


def serialize_message(record: MessageRecord) -> dict[str, Any]:
    """Message-объект; `conversation_id` задаёт путь запроса, а не тело."""
    payload: dict[str, Any] = {
        'message_id': record.message_id,
        'run_id': record.run_id,
        'role': record.role,
        'content': record.content,
        'caveat': record.caveat,
        'seq': record.seq,
        'created_at': iso_datetime(record.created_at),
    }
    citations = record.citations
    if citations:
        payload['citations'] = [citation.to_metadata() for citation in citations]
    return payload


def serialize_background_task(
    view: SubagentTaskView,
    *,
    locale: str = 'ru',
    now: datetime | None = None,
) -> dict[str, Any]:
    """Безопасная карточка фоновой задачи для view: без run/conversation id.

    Промпты, инструкции и внутренние идентификаторы скрытого разговора и
    запусков не входят; текст результата открывается отдельным owner-scoped
    запросом, чтобы список не носил содержимое в каждом poll-ответе.
    """
    row = background_task_row(view, locale=locale, now=now)
    workspace_access = getattr(view, 'workspace_access', '')
    return {
        'task_id': row['task_id'],
        'title': row['title'],
        'agent_name': row['agent_name'],
        'agent_label': row['agent_label'],
        'status': row['status'],
        'status_label': row['status_label'],
        'status_tone': row['status_tone'],
        'workspace_access': _value(workspace_access),
        'error_code': row['error_code'],
        'error_label': row['error_label'],
        'cancel_requested': row['cancel_requested'] == 'true',
        'can_cancel': row['can_cancel'] == 'true',
        'result_available': row['result_available'] == 'true',
        'result_undelivered': row['result_undelivered'] == 'true',
        'duration_ms': int(row['duration_ms']) if row['duration_ms'] else None,
        'created_at': row['created_at_iso'] or None,
        'finished_at': row['finished_at_iso'] or None,
        'deadline_at': row['deadline_at_iso'] or None,
    }


def serialize_citation_detail(detail: CitationDetailView) -> dict[str, Any]:
    """Закрытый DTO owner-scoped детали citation для Evidence Drawer.

    Карточка источника памяти содержит только вид, ref, статус, подпись,
    санитизированную выдержку и признак обрезки. Владелец, query и внутренние
    объекты в DTO не попадают.
    """
    return {
        'kind': detail.kind,
        'ref': detail.ref,
        'status': _value(detail.status),
        'label': detail.label,
        'excerpt': detail.excerpt,
        'truncated': bool(detail.truncated),
    }


def serialize_conversation_fork(fork: ConversationForkView | None) -> dict[str, Any] | None:
    """Сводка ветки разговора без идентификаторов источника."""
    if fork is None:
        return None
    return {
        'source_title': fork.source_title,
        'source_excerpt': fork.source_excerpt,
        'message_count': fork.message_count,
        'created_at': iso_datetime(fork.created_at),
    }


def serialize_conversation(record: ConversationRecord) -> dict[str, Any]:
    """Метаданные разговора без `user_id`, `thread_id` и `deleted_at`."""
    return {
        'conversation_id': record.conversation_id,
        'title': record.title,
        'agent_id': record.agent_id,
        'created_at': iso_datetime(record.created_at),
        'updated_at': iso_datetime(record.updated_at),
    }


def serialize_conversation_summary(summary: ConversationSummary) -> dict[str, Any]:
    """Строка списка разговоров с позицией истории."""
    return {
        'conversation_id': summary.conversation_id,
        'title': summary.title,
        'agent_id': summary.agent_id,
        'created_at': iso_datetime(summary.created_at),
        'updated_at': iso_datetime(summary.updated_at),
        'last_message_seq': summary.last_message_seq,
    }


def serialize_state(state: ConversationState) -> dict[str, Any]:
    """Композитное состояние разговора (контракт W6)."""
    return {
        'ok': True,
        'conversation_id': state.conversation_id,
        'message_seq': state.message_seq,
        'updated_at': iso_datetime(state.updated_at),
        'deleted': state.deleted,
        'active_run': state.active_run.as_dict() if state.active_run is not None else None,
        'latest_run': state.latest_run.as_dict() if state.latest_run is not None else None,
        'pending_proposal_ids': list(state.pending_proposal_ids),
        'queue_count': state.queue_count,
    }


def serialize_me(principal: AuthenticatedSessionDTO) -> dict[str, Any]:
    """Профиль проверенного principal без email, пароля и токена сессии."""
    return {
        'ok': True,
        'api_version': API_VERSION,
        'user_id': principal.user_id,
        'username': principal.username,
        'role': principal.role,
        'onboarding_status': _value(principal.onboarding_status),
        'locale': principal.locale,
        'palette': principal.palette,
    }
