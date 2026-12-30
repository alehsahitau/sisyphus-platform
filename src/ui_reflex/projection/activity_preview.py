"""Безопасные человеческие превью шагов агента для чата.

Источник — только маскированные `tool.detail` (`args_preview`/`result_preview`).
Сырой JSON, аргументы вызова, идентификаторы и разметка в поля превью не
попадают: из результата извлекаются проверенные поля и короткие фрагменты.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from src.application.i18n import DEFAULT_LOCALE
from src.ui_reflex.projection.chat_common import _t
from src.ui_reflex.projection.chat_format import _public_host

__all__ = ['build_activity_preview', 'empty_preview', 'first_line']

_QUOTE_MAX = 240
_ITEM_MAX = 160
_TITLE_MAX = 120
_LINE_MAX = 96
_VERSION_MAX = 32
_ITEMS_MAX = 3

_HTML_TAG = re.compile(r'<[^>]+>')
_PATH_OR_ID = re.compile(r'[/\\:#@]|[0-9a-f]{8,}', re.IGNORECASE)

_FORMAT_LABELS: dict[str, str] = {
    'markdown': 'Markdown',
    'md': 'Markdown',
    'html': 'HTML',
    'docx': 'DOCX',
    'pdf': 'PDF',
    'text/markdown': 'Markdown',
    'text/html': 'HTML',
    'application/pdf': 'PDF',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document': 'DOCX',
}

_DOCUMENT_TOOLS = frozenset({'read_document'})


def _clean_text(value: object, limit: int) -> str:
    """Нормализовать пробелы, убрать HTML-теги и обрезать с многоточием."""
    if not isinstance(value, str):
        return ''
    text = _HTML_TAG.sub(' ', value)
    text = ' '.join(text.split()).strip()
    if not text:
        return ''
    if len(text) > limit:
        return text[: max(1, limit - 1)].rstrip() + '…'
    return text


def first_line(raw: object, limit: int = _LINE_MAX) -> str:
    """Первая непустая строка текста для компактной подписи строки."""
    if not isinstance(raw, str):
        return ''
    for line in raw.splitlines():
        text = _clean_text(line, limit)
        if text:
            return text
    return ''


def _looks_structural(raw: str) -> bool:
    """Похож ли текст на сырой JSON/структурный вывод, который нельзя показывать."""
    text = raw.strip()
    if not text:
        return False
    return text[0] in '{[' or text.startswith('```')


def _parse_json_mapping(raw: str) -> Mapping[str, Any] | None:
    """Разобрать JSON-объект; битый или обрезанный текст — `None`."""
    text = str(raw or '').strip()
    if not text.startswith('{'):
        return None
    try:
        parsed = json.loads(text)
    except TypeError, ValueError:
        return None
    return parsed if isinstance(parsed, Mapping) else None


def _envelope_data(raw: str) -> Mapping[str, Any] | None:
    """Достать `data` из ACI-envelope; envelope без данных — пустой словарь."""
    parsed = _parse_json_mapping(raw)
    if parsed is None:
        return None
    data = parsed.get('data')
    if isinstance(data, Mapping):
        return data
    if 'data' in parsed or 'status' in parsed:
        return {}
    return parsed


def _plain_result(raw: str, limit: int) -> str:
    """Безопасный не-JSON текст результата как цитата; структурный вывод скрыт."""
    if not raw or _looks_structural(raw):
        return ''
    return _clean_text(raw, limit)


def _empty_fields() -> dict[str, Any]:
    """Пустые поля превью для строки без раскрываемого содержимого."""
    return {
        'preview_kind': 'none',
        'preview_title': '',
        'preview_subtitle': '',
        'preview_quote': '',
        'preview_source': '',
        'preview_items': [],
        'preview_truncated': '0',
        'preview_line': '',
        'preview_version': '',
    }


def empty_preview() -> dict[str, Any]:
    """Свежие пустые поля превью для новой строки действия."""
    return _empty_fields()


def _fields(
    *,
    kind: str,
    title: str = '',
    subtitle: str = '',
    quote: str = '',
    source: str = '',
    items: list[dict[str, str]] | None = None,
    version: str = '',
) -> dict[str, Any]:
    """Собрать согласованный набор полей превью одного вида."""
    return {
        'preview_kind': kind,
        'preview_title': title,
        'preview_subtitle': subtitle,
        'preview_quote': quote,
        'preview_source': source,
        'preview_items': items or [],
        'preview_truncated': '0',
        'preview_line': '',
        'preview_version': version,
    }


def _with_line(fields: dict[str, Any], *, truncated: bool) -> dict[str, Any]:
    """Дополнить превью одной строкой для компактного списка и флагом усечения."""
    items = fields.get('preview_items') or []
    source = str(items[0].get('text') or '') if items else ''
    for key in ('preview_quote', 'preview_subtitle', 'preview_title'):
        if source:
            break
        source = str(fields.get(key) or '')
    fields['preview_line'] = _clean_text(source, _LINE_MAX)
    fields['preview_truncated'] = '1' if truncated else '0'
    return fields


def _preview_item(label: str, value: object) -> dict[str, str] | None:
    """Элемент превью `{label, text}`; пустой текст не создаёт строку."""
    text = _clean_text(value, _ITEM_MAX)
    if not text:
        return None
    return {'label': label, 'text': text}


def _memory_label(entry: Mapping[str, Any], locale: str) -> str:
    """Безопасный заголовок записи памяти: locator или basename(path) без id."""
    locator = entry.get('locator')
    if isinstance(locator, str):
        candidate = _clean_text(locator, _TITLE_MAX)
        if candidate and not _PATH_OR_ID.search(locator):
            return candidate
    path = entry.get('path')
    if isinstance(path, str):
        base = path.replace('\\', '/').rstrip('/').rsplit('/', 1)[-1]
        stem = base.rsplit('.', 1)[0] if '.' in base else base
        candidate = _clean_text(stem, _TITLE_MAX)
        if candidate and not _PATH_OR_ID.search(stem):
            return candidate
    return _t('chat.activity.preview.source_memory', locale)


def _search_memory_preview(
    data: Mapping[str, Any] | None,
    raw_result: str,
    locale: str,
    *,
    outcome: str,
) -> dict[str, Any]:
    """Превью поиска по памяти: найденные записи или честная пустая выдача."""
    if outcome == 'empty':
        return _empty_fields()
    items: list[dict[str, str]] = []
    raw_items = data.get('items') if data is not None else None
    if isinstance(raw_items, (list, tuple)):
        for entry in raw_items:
            if not isinstance(entry, Mapping):
                continue
            item = _preview_item(_memory_label(entry, locale), entry.get('excerpt') or entry.get('text'))
            if item is not None:
                items.append(item)
            if len(items) >= _ITEMS_MAX:
                break
    if items:
        return _fields(
            kind='memory',
            source=_t('chat.activity.preview.from_memory', locale),
            items=items,
        )
    quote = _plain_result(raw_result, _QUOTE_MAX)
    if quote:
        return _fields(
            kind='memory',
            quote=quote,
            source=_t('chat.activity.preview.from_memory', locale),
        )
    return _empty_fields()


def _version_text(*values: object) -> str:
    """Версия документа только из целого числа версии, без идентификаторов."""
    for value in values:
        if isinstance(value, bool):
            continue
        if isinstance(value, int) and value >= 0:
            return str(value)[:_VERSION_MAX]
        if isinstance(value, str) and value.isdigit():
            return value[:_VERSION_MAX]
    return ''


def _format_label(raw: object) -> str:
    """Человеческое слово формата документа; неизвестный формат скрыт."""
    if not isinstance(raw, str):
        return ''
    return _FORMAT_LABELS.get(raw.strip().lower(), '')


def _document_preview(
    data: Mapping[str, Any] | None,
    args: Mapping[str, Any],
    raw_result: str,
    locale: str,
) -> dict[str, Any]:
    """Превью документа: заголовок, формат и версия без ссылок и содержимого."""
    title = _clean_text(data.get('title') if data is not None else '', _TITLE_MAX) or _t(
        'chat.activity.preview.document_title',
        locale,
    )
    raw_format = ''
    if data is not None:
        raw_format = data.get('format') or data.get('export_format') or data.get('mime_type') or ''
    if not raw_format:
        raw_format = args.get('format') or ''
    subtitle = _format_label(raw_format)
    version = _version_text(
        data.get('version') if data is not None else None,
        args.get('version'),
    )
    quote = ''
    if data is None:
        quote = _plain_result(raw_result, _QUOTE_MAX)
    return _fields(
        kind='document',
        title=title,
        subtitle=subtitle,
        quote=quote,
        source=_t('chat.activity.preview.document', locale),
        version=version,
    )


def _page_preview(
    data: Mapping[str, Any] | None,
    args: Mapping[str, Any],
    raw_result: str,
    locale: str,
) -> dict[str, Any]:
    """Превью публичной страницы: только хост и первый фрагмент текста."""
    host = ''
    if data is not None:
        host = _public_host(data.get('url')) or _public_host(data.get('final_url'))
    if not host:
        host = _public_host(args.get('url'))
    quote = _clean_text(data.get('text') if data is not None else '', _QUOTE_MAX)
    if not quote and data is None:
        quote = _plain_result(raw_result, _QUOTE_MAX)
    if not host and not quote:
        quote = _plain_result(raw_result, _QUOTE_MAX)
    if not host and not quote:
        return _empty_fields()
    return _fields(
        kind='page',
        title=host,
        quote=quote,
        source=_t('chat.activity.preview.page', locale),
    )


def _generic_preview(raw_result: str, locale: str) -> dict[str, Any]:
    """Превью прочего инструмента: только связный не-JSON текст результата."""
    text = _plain_result(raw_result, _QUOTE_MAX)
    if not text:
        return _empty_fields()
    return _fields(
        kind='text',
        quote=text,
        source=_t('chat.activity.preview.fragment', locale),
    )


def build_activity_preview(
    *,
    tool: str,
    outcome: str,
    args_preview: str = '',
    result_preview: str = '',
    result_truncated: bool = False,
    locale: str = DEFAULT_LOCALE,
) -> dict[str, Any]:
    """Собрать безопасные поля превью строки действия по `tool.detail`.

    Неизвестный или битый результат не угадывается: возвращаются пустые поля
    `preview_kind='none'`, чтобы у строки не было пустого раскрытия.
    """
    data = _envelope_data(result_preview)
    args = _parse_json_mapping(args_preview) or {}
    if tool == 'search_memory':
        fields = _search_memory_preview(data, result_preview, locale, outcome=outcome)
    elif tool in _DOCUMENT_TOOLS:
        fields = _document_preview(data, args, result_preview, locale)
    elif tool == 'fetch_public_document':
        fields = _page_preview(data, args, result_preview, locale)
    else:
        fields = _generic_preview(result_preview, locale)
    return _with_line(fields, truncated=result_truncated)
