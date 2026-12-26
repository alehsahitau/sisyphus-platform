"""Проекция предложений куратора скиллов и расписаний в JSON-строки состояния.

Сервер уже проверяет владельца и строит diff; здесь только локализованные
подписи, знаки и ограничение объёма, чтобы `rx.State` хранил примитивы, а не
объекты application-слоя и не длинные полотна `SKILL.md`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.ui_reflex.i18n import plural
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, KEYS, resolve
from src.ui_reflex.i18n.dates import format_short_datetime
from src.ui_reflex.i18n.errors import error_key, translate_error
from src.ui_reflex.projection.workspace import iso_moment_value

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.skill_curator.dto import (
        SkillProposalDetailView,
        SkillProposalDiffView,
        SkillProposalView,
    )
    from src.application.triggers.dto import TriggerView

__all__ = [
    'SKILL_DIFF_MAX_LINES',
    'skill_proposal_detail_view',
    'skill_proposal_diff_rows',
    'skill_proposal_row',
    'skill_schedule_row',
]

#: Предел строк diff предложения: остальное скрывается с явной пометкой.
SKILL_DIFF_MAX_LINES = 200
#: Предел длины одной строки/значения поля в diff-превью.
SKILL_DIFF_MAX_LINE_CHARS = 2000

_KIND_KEYS: dict[str, str] = {
    'create': 'workspace.memory.skill_proposal_kind_create',
    'update': 'workspace.memory.skill_proposal_kind_update',
}

_STATUS_KEYS: dict[str, str] = {
    'pending': 'workspace.memory.skill_proposal_status_pending',
    'applying': 'workspace.memory.skill_proposal_status_applying',
    'applied': 'workspace.memory.skill_proposal_status_applied',
    'rejected': 'workspace.memory.skill_proposal_status_rejected',
    'rolling_back': 'workspace.memory.skill_proposal_status_rolling_back',
    'rolled_back': 'workspace.memory.skill_proposal_status_rolled_back',
}

_STATUS_TONES: dict[str, str] = {
    'pending': 'warning',
    'applying': 'accent',
    'applied': 'success',
    'rejected': 'neutral',
    'rolling_back': 'warning',
    'rolled_back': 'neutral',
}

_AUTO_MODE_KEYS: dict[str, str] = {
    'disabled': 'workspace.memory.skill_proposal_auto_disabled',
    'allowed': 'workspace.memory.skill_proposal_auto_allowed',
    'blocked': 'workspace.memory.skill_proposal_auto_blocked',
    'error': 'workspace.memory.skill_proposal_auto_error',
    'user_edited': 'workspace.memory.skill_proposal_auto_user_edited',
}

_FIELD_KEYS: dict[str, str] = {
    'name': 'workspace.memory.skill_field_name',
    'description': 'workspace.memory.skill_field_description',
    'when_to_use': 'workspace.memory.skill_field_when_to_use',
    'when_not_to_use': 'workspace.memory.skill_field_when_not_to_use',
    'steps': 'workspace.memory.skill_field_steps',
    'boundaries': 'workspace.memory.skill_field_boundaries',
    'verification': 'workspace.memory.skill_field_verification',
}

_ERROR_LABEL_KEYS: dict[str, str] = {
    'base_conflict': 'workspace.memory.skill_proposal_error_base_conflict',
    'base_missing': 'workspace.memory.skill_proposal_error_base_missing',
    'storage_unavailable': 'workspace.memory.skill_proposal_error_storage_unavailable',
    'apply_failed': 'workspace.memory.skill_proposal_error_apply_failed',
}


def _format_moment(value: datetime | None, locale: str) -> str:
    """Короткая локализованная дата; отсутствие значения даёт пустую строку."""
    return format_short_datetime(value, locale)


def _clip(value: str, limit: int = SKILL_DIFF_MAX_LINE_CHARS) -> str:
    """Обрезать длинное значение превью с явным многоточием."""
    text = str(value or '')
    if len(text) <= limit:
        return text
    return text[: limit - 1] + '…'


def _kind_label(kind: str, locale: str) -> str:
    """Локализованная подпись вида предложения без сырого кода."""
    key = _KIND_KEYS.get(kind)
    return resolve(key, locale) if key else resolve('workspace.memory.skill_proposal_new_title', locale)


def _status_label(status: str, locale: str) -> str:
    """Локализованная подпись durable-статуса предложения."""
    key = _STATUS_KEYS.get(status)
    return resolve(key, locale) if key else resolve('workspace.memory.skill_proposal_status_pending', locale)


def _auto_label(auto_mode: str, locale: str) -> str:
    """Локализованная подпись решения auto-mode без машинного кода."""
    key = _AUTO_MODE_KEYS.get(auto_mode)
    return resolve(key, locale) if key else resolve('workspace.memory.skill_proposal_auto_disabled', locale)


def _error_label(code: str | None, locale: str) -> str:
    """Безопасная подпись последней ошибки: перевод известного кода или общий текст."""
    value = str(code or '').strip()
    if not value:
        return ''
    base = resolve('workspace.memory.skill_proposal_last_error', locale)
    key = _ERROR_LABEL_KEYS.get(value)
    if key is not None:
        return f'{base} {resolve(key, locale)}'
    error_token = error_key(value)
    if error_token in KEYS:
        return f'{base} {translate_error(value, locale)}'
    return f'{base} {resolve("workspace.memory.skill_proposal_apply_failed", locale)}'


def _risk_label(risk_score: float | None, locale: str) -> str:
    """Подпись оценки риска с двумя знаками; отсутствие риска — пусто."""
    if risk_score is None:
        return ''
    return resolve('workspace.memory.skill_proposal_risk', locale, score=f'{risk_score:.2f}')


def _base_row(view: SkillProposalView, locale: str) -> dict[str, str]:
    """Общие поля строки и детали предложения без содержимого из хранилища."""
    return {
        'proposal_id': view.proposal_id,
        'kind': view.kind,
        'kind_label': _kind_label(view.kind, locale),
        'target_skill_id': view.target_skill_id or '',
        'title': view.target_skill_id or resolve('workspace.memory.skill_proposal_new_title', locale),
        'status': view.status,
        'status_label': _status_label(view.status, locale),
        'status_tone': _STATUS_TONES.get(view.status, 'neutral'),
        'auto_mode': view.auto_mode,
        'auto_label': _auto_label(view.auto_mode, locale),
        'auto_reason': view.auto_reason or '',
        'risk_score': f'{view.risk_score:.2f}' if view.risk_score is not None else '',
        'risk_label': _risk_label(view.risk_score, locale),
        'source_count': str(view.source_count),
        'source_label': plural(view.source_count, 'workspace.memory.skill_proposal_sources', locale),
        'rationale_chars': str(view.rationale_chars),
        'last_error_code': view.last_error_code or '',
        'last_error_label': _error_label(view.last_error_code, locale),
        'created_at': _format_moment(view.created_at, locale),
        'created_at_iso': iso_moment_value(view.created_at),
        'updated_at': _format_moment(view.updated_at, locale),
        'updated_at_iso': iso_moment_value(view.updated_at),
        'decided_at': _format_moment(view.decided_at, locale),
        'decided_at_iso': iso_moment_value(view.decided_at),
        'applied_at': _format_moment(view.applied_at, locale),
        'applied_at_iso': iso_moment_value(view.applied_at),
        'rolled_back_at': _format_moment(view.rolled_back_at, locale),
        'rolled_back_at_iso': iso_moment_value(view.rolled_back_at),
        'applied_mode': view.applied_mode or '',
        'applied_skill_id': view.applied_skill_id or '',
        'applied_revision': view.applied_revision or '',
        'previous_revision': view.previous_revision or '',
        'is_pending': '1' if view.status == 'pending' else '0',
        'is_applied': '1' if view.status == 'applied' else '0',
        'is_busy': '1' if view.status in {'applying', 'rolling_back'} else '0',
    }


def skill_proposal_row(view: SkillProposalView, *, locale: str = DEFAULT_LOCALE) -> dict[str, str]:
    """Строка списка предложений: вид, статус, auto-вердикт, риск и источники."""
    return _base_row(view, locale)


def skill_proposal_detail_view(
    detail: SkillProposalDetailView,
    *,
    locale: str = DEFAULT_LOCALE,
    preview_slug: str = '',
) -> dict[str, str]:
    """Детальное представление с полями формы для правки и честным `content_missing`."""
    row = _base_row(detail.proposal, locale)
    fields = detail.proposed_fields
    missing = detail.content_missing or fields is None
    row.update(
        {
            'title': fields.name if fields is not None and fields.name.strip() else row['title'],
            'slug': preview_slug,
            'slug_label': (
                resolve('workspace.memory.skill_proposal_slug_label', locale, slug=preview_slug) if preview_slug else ''
            ),
            'content_missing': '1' if missing else '0',
            'rationale': '' if missing else (detail.rationale or ''),
            'base_revision': detail.base_revision or '',
            'proposed_fingerprint': detail.proposed_fingerprint,
            'name': '' if fields is None else fields.name,
            'description': '' if fields is None else fields.description,
            'when_to_use': '' if fields is None else fields.when_to_use,
            'when_not_to_use': '' if fields is None else fields.when_not_to_use,
            'steps_text': '' if fields is None else '\n'.join(fields.steps),
            'boundaries': '' if fields is None else fields.boundaries,
            'verification': '' if fields is None else fields.verification,
            'auto_reason_label': _auto_reason_label(detail.proposal.auto_reason, locale),
            'applied_mode_label': _applied_mode_label(detail.proposal.applied_mode, locale),
            'can_edit': '1' if detail.proposal.status == 'pending' and not missing else '0',
        }
    )
    return row


def _auto_reason_label(auto_reason: str | None, locale: str) -> str:
    """Безопасная подпись причины auto-mode: только общее объяснение без сырого кода."""
    if not auto_reason:
        return ''
    return resolve('workspace.memory.skill_proposal_auto_reason', locale)


def _applied_mode_label(applied_mode: str | None, locale: str) -> str:
    """Кто применил предложение: пользователь или auto-mode."""
    if applied_mode == 'auto':
        return resolve('workspace.memory.skill_proposal_applied_auto', locale)
    if applied_mode == 'manual':
        return resolve('workspace.memory.skill_proposal_applied_manual', locale)
    return ''


def _diff_kind(line: str) -> str:
    """Вид строки unified diff: заголовок, добавление, удаление или контекст."""
    if line.startswith(('+++', '---', '@@')):
        return 'meta'
    if line.startswith('+'):
        return 'added'
    if line.startswith('-'):
        return 'removed'
    return 'context'


def skill_proposal_diff_rows(
    diff: SkillProposalDiffView,
    *,
    locale: str = DEFAULT_LOCALE,
    max_lines: int = SKILL_DIFF_MAX_LINES,
) -> list[dict[str, str]]:
    """Свести серверные field-level и unified изменения в строки с ограничением объёма."""
    limit = max(1, max_lines)
    rows: list[dict[str, str]] = []
    if diff.content_missing:
        return [
            {
                'row_id': '0',
                'kind': 'notice',
                'text': resolve('workspace.memory.skill_proposal_content_missing', locale),
                'field': '',
                'field_label': '',
                'before': '',
                'after': '',
            }
        ]
    for change in diff.field_changes:
        if len(rows) >= limit:
            break
        rows.append(
            {
                'row_id': str(len(rows)),
                'kind': 'field',
                'text': '',
                'field': change.field,
                'field_label': resolve(_FIELD_KEYS.get(change.field, ''), locale)
                if change.field in _FIELD_KEYS
                else change.field,
                'before': _clip(change.before),
                'after': _clip(change.after),
            }
        )
    truncated = len(rows) >= limit and len(diff.field_changes) > len(rows)
    lines = diff.unified_diff.splitlines()
    chunk = lines[: max(0, limit - len(rows))]
    for line in chunk:
        rows.append(
            {
                'row_id': str(len(rows)),
                'kind': _diff_kind(line),
                'text': _clip(line),
                'field': '',
                'field_label': '',
                'before': '',
                'after': '',
            }
        )
    if len(lines) > len(chunk):
        truncated = True
    if truncated:
        rows.append(
            {
                'row_id': str(len(rows)),
                'kind': 'notice',
                'text': resolve('workspace.memory.diff_truncated', locale, count=limit),
                'field': '',
                'field_label': '',
                'before': '',
                'after': '',
            }
        )
    return rows


def _interval_label(seconds: int | None, locale: str) -> str:
    """Человекочитаемая подпись интервала без выдуманных единиц."""
    if not seconds:
        return resolve('workspace.memory.skill_schedule_next_none', locale)
    if seconds % 86_400 == 0:
        return resolve('workspace.memory.skill_schedule_interval_summary_days', locale, days=seconds // 86_400)
    if seconds % 3_600 == 0:
        return resolve('workspace.memory.skill_schedule_interval_summary_hours', locale, hours=seconds // 3_600)
    return resolve(
        'workspace.memory.skill_schedule_interval_summary_minutes',
        locale,
        minutes=max(1, seconds // 60),
    )


def skill_schedule_row(view: TriggerView, *, locale: str = DEFAULT_LOCALE) -> dict[str, str]:
    """Строка расписания `skill_curation` владельца с next fire и состоянием."""
    if view.schedule_type == 'cron':
        schedule_label = resolve(
            'workspace.memory.skill_schedule_cron_summary',
            locale,
            cron=view.cron_expr or '',
            timezone=view.timezone,
        )
        interval_days = ''
    else:
        schedule_label = _interval_label(view.interval_seconds, locale)
        schedule_label = resolve(
            'workspace.memory.skill_schedule_interval_timezone',
            locale,
            schedule=schedule_label,
            timezone=view.timezone,
        )
        interval_days = (
            str(view.interval_seconds // 86_400)
            if view.interval_seconds and view.interval_seconds % 86_400 == 0
            else ''
        )
    failures = int(view.consecutive_failures or 0)
    return {
        'trigger_id': view.trigger_id,
        'name': view.name,
        'kind': view.kind,
        'schedule_type': view.schedule_type,
        'cron_expr': view.cron_expr or '',
        'interval_days': interval_days,
        'interval_seconds': str(view.interval_seconds or 0),
        'timezone': view.timezone,
        'schedule_label': schedule_label,
        'enabled': '1' if view.enabled else '0',
        'enabled_label': resolve(
            'workspace.memory.skill_schedule_enabled' if view.enabled else 'workspace.memory.skill_schedule_disabled',
            locale,
        ),
        'enabled_tone': 'success' if view.enabled else 'neutral',
        'next_fire_at': _format_moment(view.next_fire_at, locale),
        'next_fire_at_iso': iso_moment_value(view.next_fire_at),
        'consecutive_failures': str(failures),
        'failures_label': plural(failures, 'workspace.memory.skill_schedule_failures', locale) if failures else '',
    }
