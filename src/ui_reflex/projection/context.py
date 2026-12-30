"""Чистая проекция снимка контекста и исхода `/compact` для инспектора.

Модуль не импортирует Reflex и не зависит от БД/графа: переводит
`RunContextPayload` (`run.terminal.context`) в плоские строки для вкладки
«Контекст». Неизвестные значения (`None`) явно помечаются как неизвестные и
никогда не подменяются нулём; явный `cache_read_tokens == 0` отображается как `0`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from src.application.identity.user_locale import DEFAULT_LOCALE, normalize_locale
from src.application.runs.compaction import CompactionOutcome, CompactionResult, ContextSnapshot
from src.ui_reflex.i18n.catalog import resolve

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'ContextInspectorView',
    'format_context_inspector',
    'format_token_count',
]


def format_token_count(value: int, *, locale: str = DEFAULT_LOCALE) -> str:
    """Отформатировать число токенов с разделителем разрядов для выбранной локали."""
    resolved_locale = normalize_locale(locale)
    formatted = f'{value:,}'
    return formatted.replace(',', ' ') if resolved_locale == 'ru' else formatted


def _compaction_message(result: CompactionResult, *, locale: str) -> str:
    """Подобрать понятную подпись исхода ручного сжатия."""
    if result.status is CompactionOutcome.COMPACTED:
        key = (
            'chat.inspector.context_compaction_done_focused'
            if result.focus_applied
            else 'chat.inspector.context_compaction_done'
        )
        return resolve(key, locale, count=result.messages_compacted)
    if result.status is CompactionOutcome.SKIPPED_SHORT_HISTORY:
        return resolve('chat.inspector.context_compaction_short', locale)
    if result.status is CompactionOutcome.SKIPPED_DUPLICATE:
        return resolve('chat.inspector.context_compaction_duplicate', locale)
    if result.status is CompactionOutcome.SKIPPED_UNSAFE_BOUNDARY:
        return resolve('chat.inspector.context_compaction_unsafe', locale)
    return resolve('chat.inspector.context_compaction_failed', locale)


def _model_label(provider: str, model: str) -> str:
    """Собрать короткую подпись фактической модели (`provider / model` или `model`)."""
    if provider and model:
        return f'{provider} / {model}'
    return model or provider


@dataclass(frozen=True, slots=True)
class ContextInspectorView:
    """Плоская модель карточки контекста для вкладки «Контекст» инспектора."""

    has_panel: bool = False
    title: str = ''
    rows: tuple[dict[str, str], ...] = ()
    fill_percent: int = 0
    has_fill_percent: bool = False
    compaction_status: str = ''
    compaction_text: str = ''
    has_compaction_status: bool = False


def format_context_inspector(
    raw_context: Mapping[str, Any] | ContextSnapshot | None,
    *,
    locale: str = DEFAULT_LOCALE,
) -> ContextInspectorView:
    """Собрать view-модель контекста из `run.terminal.context`."""
    resolved_locale = normalize_locale(locale)
    snapshot = raw_context if isinstance(raw_context, ContextSnapshot) else ContextSnapshot.from_payload(raw_context)
    if snapshot is None:
        return ContextInspectorView()

    unknown = resolve('chat.inspector.context_unknown', resolved_locale)
    fill_percent_opt = snapshot.fill_percent()
    if snapshot.input_tokens is not None and snapshot.context_window is not None and fill_percent_opt is not None:
        tokens_display = resolve(
            'chat.inspector.context_tokens_with_window',
            resolved_locale,
            tokens=format_token_count(snapshot.input_tokens, locale=resolved_locale),
            window=format_token_count(snapshot.context_window, locale=resolved_locale),
            percent=fill_percent_opt,
        )
    elif snapshot.input_tokens is not None:
        tokens_display = resolve(
            'chat.inspector.context_tokens_value',
            resolved_locale,
            tokens=format_token_count(snapshot.input_tokens, locale=resolved_locale),
        )
    else:
        tokens_display = unknown

    window_display = (
        resolve(
            'chat.inspector.context_tokens_value',
            resolved_locale,
            tokens=format_token_count(snapshot.context_window, locale=resolved_locale),
        )
        if snapshot.context_window is not None
        else unknown
    )

    cache_display = (
        resolve(
            'chat.inspector.context_tokens_value',
            resolved_locale,
            tokens=format_token_count(snapshot.cache_read_tokens, locale=resolved_locale),
        )
        if snapshot.cache_read_tokens is not None
        else unknown
    )

    model_display = _model_label(snapshot.provider, snapshot.model) or unknown

    rows = (
        {'label': resolve('chat.inspector.context_label_tokens', resolved_locale), 'value': tokens_display},
        {'label': resolve('chat.inspector.context_label_window', resolved_locale), 'value': window_display},
        {'label': resolve('chat.inspector.context_label_cache_read', resolved_locale), 'value': cache_display},
        {'label': resolve('chat.inspector.context_label_model', resolved_locale), 'value': model_display},
    )

    compaction_status = ''
    compaction_text = ''
    if snapshot.compaction is not None:
        compaction_status = snapshot.compaction.status.value
        compaction_text = _compaction_message(snapshot.compaction, locale=resolved_locale)

    return ContextInspectorView(
        has_panel=True,
        title=resolve('chat.inspector.context_usage_title', resolved_locale),
        rows=rows,
        fill_percent=fill_percent_opt or 0,
        has_fill_percent=fill_percent_opt is not None,
        compaction_status=compaction_status,
        compaction_text=compaction_text,
        has_compaction_status=bool(compaction_text),
    )
