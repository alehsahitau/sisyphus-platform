"""Адаптеры рабочей области: запуски, MCP, память и решения.

Каждая функция переводит read-модель application-слоя в JSON-примитивы для
`rx.State`: без объектов рантайма и без бизнес-правил, которые живут в
use cases. Редуктор чата — в `projection.chat`.
"""

from __future__ import annotations

import difflib
import re
from typing import TYPE_CHECKING, Any

from src.application.approvals.proposal_service import (
    SIDE_EFFECT_KINDS,
    SUPPORT_ISSUE_SECTION,
    proposal_kind,
    review_applies_to_text,
)
from src.application.events import RunStatus
from src.application.runs.policy import ACTIVE_RUN_STATUSES
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve
from src.ui_reflex.i18n.dates import format_short_datetime
from src.ui_reflex.i18n.errors import translate_error
from src.ui_reflex.projection.status import RUN_STATUS_TONES, run_status_label

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.approvals.dto import Decision, Proposal
    from src.application.conversations.dto import ConversationShareRecord
    from src.application.memory_workspace.ui_queries import (
        MemoryFileMeta,
        MemoryInboxView,
        MemoryRevisionDiff,
        MemoryRevisionSummary,
    )
    from src.application.runs.dto import RunRecord
    from src.application.user_skills.dto import UserSkillView

__all__ = [
    'RUN_STATUS_TONES',
    'approval_view',
    'decision_history_view',
    'iso_moment_value',
    'mcp_server_view',
    'mcp_tool_view',
    'memory_diff_rows',
    'memory_file_row',
    'memory_inbox_row',
    'memory_revision_row',
    'memory_skill_row',
    'proposal_queue_view',
    'run_status_label',
    'run_view',
    'share_link_view',
]

#: Длина префикса `run_id` в строке списка; полный id остаётся в подсказке.
_SHORT_ID_LENGTH = 8

_TOKEN_RE = re.compile(r'(\s+|\S+)')


def _append_diff_span(spans: list[dict[str, str]], kind: str, text: str) -> None:
    """Дописать фрагмент, склеив его с соседним того же вида."""
    if not text:
        return
    if spans and spans[-1]['kind'] == kind:
        spans[-1]['text'] += text
    else:
        spans.append({'kind': kind, 'text': text})


def _inline_diff(before: str, after: str) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """Пословные спаны «было/стало»: `equal`/`delete` и `equal`/`insert`.

    Токены сохраняют пробелы и переносы, поэтому склейка текстов спанов каждого
    списка точно восстанавливает исходный текст.
    """
    before_tokens = _TOKEN_RE.findall(before)
    after_tokens = _TOKEN_RE.findall(after)
    before_spans: list[dict[str, str]] = []
    after_spans: list[dict[str, str]] = []
    matcher = difflib.SequenceMatcher(a=before_tokens, b=after_tokens, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == 'equal':
            text = ''.join(before_tokens[i1:i2])
            _append_diff_span(before_spans, 'equal', text)
            _append_diff_span(after_spans, 'equal', text)
            continue
        if tag in {'replace', 'delete'}:
            _append_diff_span(before_spans, 'delete', ''.join(before_tokens[i1:i2]))
        if tag in {'replace', 'insert'}:
            _append_diff_span(after_spans, 'insert', ''.join(after_tokens[j1:j2]))
    return before_spans, after_spans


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


def _review_card_fields(proposal: Proposal) -> dict[str, str]:
    """Поля карточки из вердикта предварительного ревью (если он сохранён)."""
    evidence = proposal.evidence or {}
    review = evidence.get('review')
    if not isinstance(review, dict):
        return {}
    verdict = str(review.get('verdict') or '').strip()
    if not verdict:
        return {}
    findings = review.get('findings')
    finding_items = [str(item).strip() for item in findings] if isinstance(findings, (list, tuple)) else []
    refs = review.get('evidence_refs')
    ref_items = [str(item).strip() for item in refs] if isinstance(refs, (list, tuple)) else []
    return {
        'review_verdict': verdict,
        'review_status': str(review.get('status') or '').strip(),
        'review_findings': '\n'.join(item for item in finding_items if item),
        'review_evidence_refs': ', '.join(item for item in ref_items if item),
        'review_applies_to_current': '1' if review_applies_to_text(evidence, proposal.after_text) else '0',
    }


def approval_view(proposal: Proposal, *, locale: str = DEFAULT_LOCALE) -> dict[str, Any]:
    """Собрать данные карточки подтверждения из durable-предложения.

    Side-effect виды (`mcp_tool`, `support_issue`) разрешают действие после
    подтверждения: внешний вызов показывает аргументы, обращение — тему/тело.
    Для остальных предложений строится пословный diff «было/стало», чтобы
    правка текста не выдавалась за вызов инструмента.
    """
    evidence = proposal.evidence or {}
    kind = proposal_kind(proposal)
    card: dict[str, Any] = {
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
    if kind not in SIDE_EFFECT_KINDS:
        empty_text = resolve('workspace.approval.empty', locale)
        if proposal.before_text:
            diff_before, diff_after = _inline_diff(proposal.before_text, proposal.after_text)
        else:
            diff_before = [{'kind': 'equal', 'text': empty_text}]
            diff_after = [{'kind': 'insert', 'text': proposal.after_text}] if proposal.after_text else []
        card.update(
            {
                'section': proposal.section,
                'before_text': proposal.before_text or empty_text,
                'diff_before': diff_before,
                'diff_after': diff_after,
            }
        )
    review_fields = _review_card_fields(proposal)
    return {**review_fields, **card}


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
        'last_error': translate_error('mcp_unavailable', locale) if item.last_error else '',
        'token_configured': '1' if getattr(item, 'token_configured', False) else '0',
        'token_hint': str(getattr(item, 'token_hint', '') or ''),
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


def decision_history_view(
    proposal: Proposal,
    *,
    decision: Decision | None = None,
    locale: str = DEFAULT_LOCALE,
) -> dict[str, str]:
    """Строка истории решений владельца вместе с записанным решением.

    `decision` приходит из owner-scoped запроса: чужие решения сюда не
    попадают. Причина отказа показывается только владельцу, который уже
    видит собственное предложение.
    """
    evidence = proposal.evidence or {}
    kind = proposal_kind(proposal)
    status_key = _DECISION_STATUS_KEYS.get(proposal.status.value)
    rejected = decision is not None and decision.decision == 'reject'
    review_fields = _review_card_fields(proposal)
    if decision is not None and decision.edited_after_text:
        review_fields['review_applies_to_current'] = '0'
    return {
        **review_fields,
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
        'decision': decision.decision if decision is not None else '',
        'edited_by_user': '1' if decision is not None and decision.edited_by_user else '0',
        'edited_after_text': decision.edited_after_text if decision is not None else '',
        'comment': decision.comment if rejected and decision is not None else '',
    }


def proposal_queue_view(proposal: Proposal, *, locale: str = DEFAULT_LOCALE) -> dict[str, Any]:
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


_MEMORY_AUTHOR_KEYS: dict[str, str] = {
    'user': 'workspace.memory.author_user',
    'curator': 'workspace.memory.author_curator',
    'system': 'workspace.memory.author_system',
}

#: Предел строк unified-diff, отдаваемых в состояние: дальше показывается
#: явная пометка об обрезке, а не тихая неполная картина.
MEMORY_DIFF_MAX_LINES = 600


def memory_file_row(meta: MemoryFileMeta, *, selected: bool, locale: str = DEFAULT_LOCALE) -> dict[str, str]:
    """Строка файла активной ревизии: путь, размер и признаки ядра/выбора."""
    return {
        'path': meta.path,
        'size_bytes': str(meta.size_bytes),
        'size_label': resolve('workspace.memory.file_size', locale, size=meta.size_bytes),
        'is_core': '1' if meta.is_core else '0',
        'is_selected': '1' if selected else '0',
    }


def memory_revision_row(summary: MemoryRevisionSummary, *, locale: str = DEFAULT_LOCALE) -> dict[str, str]:
    """Строка истории ревизии: автор, дата, активность и затронутые файлы."""
    author_key = _MEMORY_AUTHOR_KEYS.get(summary.author, _MEMORY_AUTHOR_KEYS['system'])
    changed_paths_text = (
        resolve('workspace.memory.changed_paths', locale, paths=', '.join(summary.changed_paths))
        if summary.changed_paths
        else ''
    )
    return {
        'revision_id': str(summary.revision_id),
        'revision_label': f'v{summary.revision_id}',
        'parent_revision': str(summary.parent_revision or 0),
        'author': summary.author,
        'author_label': resolve(author_key, locale),
        'created_at': _format_moment(summary.created_at, locale),
        'created_at_iso': iso_moment_value(summary.created_at),
        'is_active': '1' if summary.is_active else '0',
        'file_count': str(summary.file_count),
        'file_count_label': resolve('workspace.memory.files_count', locale, count=summary.file_count),
        'changed_paths_text': changed_paths_text,
    }


def memory_diff_rows(
    diff: MemoryRevisionDiff,
    *,
    locale: str = DEFAULT_LOCALE,
    max_lines: int = MEMORY_DIFF_MAX_LINES,
) -> list[dict[str, str]]:
    """Собрать unified-diff строки ревизии; добавления и удаления помечены знаком."""
    rows: list[dict[str, str]] = []
    truncated = False
    for change in diff.changes:
        before_lines = change.before.splitlines()
        after_lines = change.after.splitlines()
        lines = list(
            difflib.unified_diff(
                before_lines,
                after_lines,
                fromfile=change.path,
                tofile=change.path,
                lineterm='',
            )
        )
        for line in lines:
            if len(rows) >= max_lines:
                truncated = True
                break
            if line.startswith(('+++', '---', '@@')):
                kind = 'meta'
            elif line.startswith('+'):
                kind = 'added'
            elif line.startswith('-'):
                kind = 'removed'
            else:
                kind = 'context'
            rows.append({'row_id': str(len(rows)), 'kind': kind, 'text': line})
        if truncated:
            break
    if truncated:
        rows.append(
            {
                'row_id': str(len(rows)),
                'kind': 'notice',
                'text': resolve('workspace.memory.diff_truncated', locale, count=max_lines),
            }
        )
    return rows


def memory_inbox_row(item: MemoryInboxView, *, locale: str = DEFAULT_LOCALE) -> dict[str, str]:
    """Строка предложения inbox: текст либо честный признак отсутствия объекта."""
    return {
        'inbox_id': item.inbox_id,
        'text': '' if item.content_missing else item.text,
        'content_missing': '1' if item.content_missing else '0',
        'created_at': _format_moment(item.created_at, locale),
        'created_at_iso': iso_moment_value(item.created_at),
    }


def memory_skill_row(view: UserSkillView) -> dict[str, str]:
    """Строка пользовательского скилла и значения полей для формы правки."""
    fields = view.fields
    return {
        'skill_id': view.skill_id,
        'revision': view.revision,
        'title': view.title,
        'description': fields.description,
        'when_to_use': fields.when_to_use,
        'when_not_to_use': fields.when_not_to_use,
        'steps_text': '\n'.join(fields.steps),
        'boundaries': fields.boundaries,
        'verification': fields.verification,
    }


#: Подписи платформенных агентов по серверному `agent_id`; id остаётся в проекции.
_AGENT_LABEL_KEYS: dict[str, str] = {
    'default': 'agent_labels.default',
    'assistant': 'agent_labels.assistant',
    'support_assistant': 'agent_labels.support_assistant',
    'research_assistant': 'agent_labels.research_assistant',
    'support': 'agent_labels.support',
}


def _agent_label(agent_id: str, locale: str) -> str:
    """Локализованная подпись агента; неизвестный id не показывается сырым."""
    key = _AGENT_LABEL_KEYS.get(agent_id, _AGENT_LABEL_KEYS['default'])
    return resolve(key, locale)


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
        locale: Язык аккаунта для дат и подписи агента.

    Returns:
        Примитивы для `rx.State`: полный и сокращённый `run_id`, сырой и
        локализованный `agent_id`, статус с тоном бейджа и флаг ожидания
        решения HITL.
    """
    return {
        'run_id': run.run_id,
        'run_id_short': _short_run_id(run.run_id),
        'is_scheduled': '1' if getattr(run, 'execution_class', '') == 'scheduled' else '0',
        'conversation_id': run.conversation_id,
        'conversation_title': conversation_title,
        'agent_id': run.agent_id,
        'agent_label': _agent_label(run.agent_id, locale),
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
        'detail': (translate_error(str(run.error_code or ''), locale) if (run.error_code or run.error_message) else ''),
    }
