"""Адаптеры рабочей области: запуски, MCP, память и решения.

Каждая функция переводит read-модель application-слоя в JSON-примитивы для
`rx.State`: без объектов рантайма и без бизнес-правил, которые живут в
use cases. Редуктор чата — в `projection.chat`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.application.approvals.proposal_service import (
    SUPPORT_ISSUE_SECTION,
    proposal_kind,
)
from src.application.events import RunStatus
from src.application.runs.policy import ACTIVE_RUN_STATUSES
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve
from src.ui_reflex.i18n.dates import format_short_datetime

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.approvals.dto import Proposal
    from src.application.conversations.dto import ConversationShareRecord
    from src.application.memory.dto import MemoryView
    from src.application.runs.dto import RunRecord

__all__ = [
    'RUN_STATUS_TONES',
    'approval_view',
    'decision_history_view',
    'iso_moment_value',
    'mcp_server_view',
    'mcp_tool_view',
    'memory_view',
    'proposal_queue_view',
    'run_status_label',
    'run_view',
    'share_link_view',
]

#: Человекочитаемые статусы запуска (общие для чата и workspace).
_RUN_STATUS_KEYS: dict[str, str] = {
    'idle': 'chat.status_idle',
    RunStatus.ACCEPTED.value: 'chat.status_accepted',
    RunStatus.RUNNING.value: 'chat.status_running',
    RunStatus.AWAITING_DECISION.value: 'chat.status_awaiting_decision',
    RunStatus.COMPLETED.value: 'chat.status_completed',
    RunStatus.DEGRADED.value: 'chat.status_degraded',
    RunStatus.FAILED.value: 'chat.status_failed',
    RunStatus.CANCELLED.value: 'chat.status_cancelled',
    RunStatus.INTERRUPTED.value: 'chat.status_interrupted',
}


#: Тон статуса запуска — единственный источник для бейджа и точки в чате.
#: Расхождение копий давало `cancelled` то нейтральным, то опасным.
RUN_STATUS_TONES: dict[str, str] = {
    RunStatus.ACCEPTED.value: 'neutral',
    RunStatus.RUNNING.value: 'accent',
    RunStatus.AWAITING_DECISION.value: 'warning',
    RunStatus.COMPLETED.value: 'success',
    RunStatus.DEGRADED.value: 'warning',
    RunStatus.FAILED.value: 'danger',
    RunStatus.CANCELLED.value: 'neutral',
    RunStatus.INTERRUPTED.value: 'danger',
}

#: Длина префикса `run_id` в строке списка; полный id остаётся в подсказке.
_SHORT_ID_LENGTH = 8


def _format_moment(value: datetime | None, locale: str = DEFAULT_LOCALE) -> str:
    """Отформатировать момент для компактной карточки/строки истории."""
    return format_short_datetime(value, locale)


def iso_moment_value(value: datetime | None) -> str:
    """ISO-8601 рядом с готовой строкой: по нему компонент рисует момент.

    Строка остаётся для `title`, серверных текстов и E2E, поэтому пара
    «строка + ISO» — обязательный контракт проекции, а не дубль: формат строки
    локализован на сервере, ISO не зависит от локали вообще.
    """
    return value.isoformat() if value is not None else ''


def _short_run_id(run_id: str) -> str:
    """Сократить `run_id` для строки списка, сохранив узнаваемый префикс.

    Полный идентификатор передаётся рядом как подсказка (`title`), поэтому
    сокращение не отнимает возможность сослаться на конкретный запуск.
    """
    value = run_id.strip()
    return f'{value[:_SHORT_ID_LENGTH]}…' if len(value) > _SHORT_ID_LENGTH else value


def run_status_label(status: str | RunStatus, locale: str = DEFAULT_LOCALE) -> str:
    """Вернуть человекочитаемый статус запуска на языке интерфейса."""
    value = status.value if isinstance(status, RunStatus) else str(status)
    key = _RUN_STATUS_KEYS.get(value)
    return resolve(key, locale) if key is not None else value


def share_link_view(record: ConversationShareRecord, *, now: datetime, locale: str = DEFAULT_LOCALE) -> dict[str, str]:
    """Показ состояния ссылки в панели владельца.

    Args:
        record: Ссылка из хранилища.
        now: Текущее время для статуса `active/expired`.
        locale: Язык аккаунта для подписи срока.

    Returns:
        Примитивы для `rx.State`: идентификатор, статус и подпись срока.
    """
    expires = record.expires_at
    active = expires is not None and expires > now
    return {
        'share_id': record.share_id,
        'status': 'active' if active else 'expired',
        'status_label': resolve('workspace.share.active' if active else 'workspace.share.expired', locale),
        'expires_label': _format_moment(expires, locale),
        'expires_at_iso': iso_moment_value(expires),
    }


def approval_view(proposal: Proposal, *, locale: str = DEFAULT_LOCALE) -> dict[str, str]:
    """Собрать данные карточки подтверждения из durable-предложения.

    Два вида: вызов внешнего инструмента (`mcp_tool`, аргументы) и обращение
    в поддержку (`support_issue`, тема и тело). Оба — разрешение side effect
    после подтверждения, а не правка текста, поэтому diff не строится.
    """
    evidence = proposal.evidence or {}
    kind = proposal_kind(proposal)
    return {
        'proposal_id': proposal.proposal_id,
        'kind': kind,
        'kind_label': _decision_kind_label(kind, locale),
        'tool': str(evidence.get('tool') or ''),
        'rationale': proposal.rationale or resolve('workspace.approval.no_rationale', locale),
        'after_text': proposal.after_text,
        'base_version': f'v{proposal.base_version}',
        'origin_subagent': proposal.origin_subagent,
        'issue_title': str(evidence.get('title') or ''),
        'issue_repo': str(evidence.get('repo') or ''),
        'issue_labels': ', '.join(str(item) for item in evidence.get('labels') or ()),
    }


def mcp_server_view(item: Any, *, locale: str = DEFAULT_LOCALE) -> dict[str, str]:
    """Строка сервера MCP без секретов."""
    status_key = {'active': 'active', 'disabled': 'disabled', 'error': 'error'}.get(item.status)
    return {
        'server_id': item.server_id,
        'name': item.name,
        'url': item.url,
        'status': item.status,
        'status_label': resolve(f'workspace.mcp.status_{status_key}', locale) if status_key else item.status,
        'revision': str(item.revision),
        'allow_data_egress': '1' if item.allow_data_egress else '0',
        'last_error': item.last_error,
    }


def mcp_tool_view(server_id: str, item: Any, *, locale: str = DEFAULT_LOCALE) -> dict[str, str]:
    """Строка инструмента MCP с риск-классом и состоянием подтверждения."""
    risk = item.risk if item.risk in {'read', 'write', 'destructive'} else ''
    return {
        'server_id': server_id,
        'name': item.name,
        'description': item.description,
        'risk': item.risk,
        'risk_label': resolve(f'workspace.mcp.risk_{risk}', locale) if risk else item.risk,
        'requires_approval': '1' if item.requires_approval else '0',
        'enabled': '1' if item.enabled else '0',
        'state_label': resolve(
            'workspace.mcp.state_approved' if item.enabled else 'workspace.mcp.state_pending', locale
        ),
        'schema_text': item.schema_text,
    }


_DECISION_STATUS_KEYS: dict[str, str] = {
    'pending': 'workspace.decision.status.pending',
    'approved': 'workspace.decision.status.approved',
    'rejected': 'workspace.decision.status.rejected',
    'expired': 'workspace.decision.status.expired',
    'superseded': 'workspace.decision.status.superseded',
}

_DECISION_KIND_KEYS: dict[str, str] = {
    'mcp_tool': 'workspace.decision.kind.mcp_tool',
    SUPPORT_ISSUE_SECTION: 'workspace.decision.kind.support_issue',
}


def _decision_kind_label(kind: str, locale: str) -> str:
    """Подпись вида решения; неизвестный код остаётся машинной строкой."""
    kind_key = _DECISION_KIND_KEYS.get(kind)
    return resolve(kind_key, locale) if kind_key is not None else kind


def decision_history_view(proposal: Proposal, *, locale: str = DEFAULT_LOCALE) -> dict[str, str]:
    """Строка истории решений без доступа к чужим объектам."""
    evidence = proposal.evidence or {}
    kind = proposal_kind(proposal)
    status_key = _DECISION_STATUS_KEYS.get(proposal.status.value)
    return {
        'proposal_id': proposal.proposal_id,
        'kind': kind,
        'kind_label': _decision_kind_label(kind, locale),
        'section': str(evidence.get('tool') or evidence.get('title') or proposal.section),
        'status': proposal.status.value,
        'status_label': resolve(status_key, locale) if status_key is not None else proposal.status.value,
        'rationale': proposal.rationale or '',
        'run_id': proposal.run_id,
        'conversation_id': proposal.conversation_id,
        'created_at': _format_moment(proposal.created_at, locale),
        'created_at_iso': iso_moment_value(proposal.created_at),
        'decided_at': _format_moment(proposal.decided_at, locale),
        'decided_at_iso': iso_moment_value(proposal.decided_at),
        'is_pending': '1' if proposal.status.value == 'pending' else '0',
    }


def proposal_queue_view(proposal: Proposal, *, locale: str = DEFAULT_LOCALE) -> dict[str, str]:
    """Карточка решения для «Сегодня»: контекст объекта и запуска."""
    card = approval_view(proposal, locale=locale)
    card.update(
        {
            'run_id': proposal.run_id,
            'conversation_id': proposal.conversation_id,
            'created_at': _format_moment(proposal.created_at, locale),
            'created_at_iso': iso_moment_value(proposal.created_at),
        }
    )
    return card


_MEMORY_KIND_KEYS: dict[str, str] = {
    'semantic': 'workspace.memory.kind_semantic',
    'episodic': 'workspace.memory.kind_episodic',
    'procedural': 'workspace.memory.kind_procedural',
}

_MEMORY_STATUS_KEYS: dict[str, str] = {
    'candidate': 'workspace.memory.status_candidate',
    'active': 'workspace.memory.status_active',
    'superseded': 'workspace.memory.status_superseded',
    'rejected': 'workspace.memory.status_rejected',
    'revoked': 'workspace.memory.status_revoked',
    'expired': 'workspace.memory.status_expired',
}


def memory_view(item: MemoryView, *, locale: str = DEFAULT_LOCALE) -> dict[str, str]:
    """Строка/карточка памяти без PII-полей и объектов рантайма."""
    kind_key = _MEMORY_KIND_KEYS.get(item.kind.value)
    status_key = _MEMORY_STATUS_KEYS.get(item.status.value)
    return {
        'memory_id': str(item.memory_id),
        'logical_id': str(item.logical_id),
        'revision': str(item.revision),
        'kind': item.kind.value,
        'kind_label': resolve(kind_key, locale) if kind_key else item.kind.value,
        'content': item.content,
        'value_text': item.value_text,
        'slot_key': item.slot_key or '',
        'status': item.status.value,
        'status_label': resolve(status_key, locale) if status_key else item.status.value,
        'confirmation': item.confirmation_state.value,
        'scope': f'{item.scope_type.value}:{item.scope_id}' if item.scope_id else item.scope_type.value,
        'origin': item.origin_type.value,
        'is_pinned': '1' if item.is_pinned else '0',
        'is_candidate': '1' if item.status.value == 'candidate' else '0',
        'is_historical': '1' if item.is_historical else '0',
        'observed_at': _format_moment(item.observed_at, locale),
        'observed_at_iso': iso_moment_value(item.observed_at),
        'valid_from': _format_moment(item.valid_from, locale),
        'valid_from_iso': iso_moment_value(item.valid_from),
        'valid_to': _format_moment(item.valid_to, locale),
        'valid_to_iso': iso_moment_value(item.valid_to),
        'source_ref': item.source_ref or '',
        'source_refs_text': ', '.join(item.source_refs),
    }


def run_view(
    run: RunRecord,
    *,
    needs_resume: bool = False,
    conversation_title: str = '',
    locale: str = DEFAULT_LOCALE,
) -> dict[str, str]:
    """Строка истории запусков без журнала событий.

    Args:
        run: Запуск из read-модели.
        needs_resume: Все решения batch'а записаны, но worker ещё не продолжил run.
        conversation_title: Пользовательский заголовок разговора (если известен).
        locale: Язык аккаунта для дат.

    Returns:
        Примитивы для `rx.State`: полный и сокращённый `run_id`, статус с тоном
        бейджа и флаг ожидания решения HITL.
    """
    return {
        'run_id': run.run_id,
        'run_id_short': _short_run_id(run.run_id),
        'conversation_id': run.conversation_id,
        'conversation_title': conversation_title,
        'agent_id': run.agent_id,
        'status': run.status.value,
        'status_label': run_status_label(run.status, locale),
        'status_tone': RUN_STATUS_TONES.get(run.status.value, 'neutral'),
        'created_at': _format_moment(run.created_at, locale),
        'created_at_iso': iso_moment_value(run.created_at),
        'finished_at': _format_moment(run.finished_at, locale),
        'finished_at_iso': iso_moment_value(run.finished_at),
        'is_active': '1' if run.status in ACTIVE_RUN_STATUSES else '0',
        'needs_resume': '1' if needs_resume else '0',
        'is_hitl': '1' if needs_resume or run.status is RunStatus.AWAITING_DECISION else '0',
        'detail': run.error_message or '',
    }
