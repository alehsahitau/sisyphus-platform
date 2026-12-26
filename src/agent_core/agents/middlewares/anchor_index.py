"""Детерминированный индекс структурных якорей сжимаемой истории (без LLM).

Перед суммаризацией из вытесняемых сообщений регулярками извлекаются
структурные факты: UUID и именованные идентификаторы сущностей, пути VFS/S3,
URL, коды ошибок/статусов и числовые ограничения. Индекс не перефразируется
моделью: он вставляется в итоговый блок сжатия рядом с LLM-сводкой, чтобы
точные значения пережили compaction без доверия к пересказу.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    'DEFAULT_MAX_ANCHORS',
    'DEFAULT_MAX_ANCHOR_CHARS',
    'DEFAULT_MAX_TOTAL_CHARS',
    'Anchor',
    'AnchorIndex',
    'AnchorIndexExtractor',
    'AnchorKind',
    'extract_anchor_index',
]

#: Тип структурного якоря; порядок объявления задаёт стабильный порядок вывода.
type AnchorKind = Literal['uuid', 'entity', 'path', 'url', 'error_code', 'numeric']

_ANCHOR_KIND_ORDER: tuple[AnchorKind, ...] = ('uuid', 'entity', 'path', 'url', 'error_code', 'numeric')

DEFAULT_MAX_ANCHORS = 200
DEFAULT_MAX_ANCHOR_CHARS = 300
DEFAULT_MAX_TOTAL_CHARS = 12000

_UUID = re.compile(
    r'(?<![0-9a-fA-F-])[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?![0-9a-fA-F-])'
)
_ENTITY = re.compile(
    r'\b(?:episode_id|proposal_id|conversation_id|goal_id|trigger_id|skill_id)["\']?\s*[:=]\s*["\']?([A-Za-z0-9][A-Za-z0-9_.:@/-]*)',
    re.IGNORECASE,
)
_PATH = re.compile(
    r'(?<![\w./:-])/(?:skills|memory|memories|product-memory|input|conversation_history)/[A-Za-z0-9._~/-]*'
)
_S3_KEY = re.compile(r'(?<![\w./:-])users/[A-Za-z0-9._-]+/(?:memory|skills|input|staging|product)/[A-Za-z0-9._~/-]*')
_URL = re.compile(r'https?://[^\s<>"\'`)\]}]+', re.IGNORECASE)
_ERROR_ASSIGNMENT = re.compile(
    r'\b(?:error_code|error|status_code)\b\s*[:=]\s*["\']?([a-z][a-z0-9]*(?:_[a-z0-9]+)*)',
    re.IGNORECASE,
)
_SNAKE_CODE = re.compile(r'\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b')
_ISO_DATE = re.compile(r'(?<![\d-])\d{4}-\d{2}-\d{2}(?![\d-])')
_DOTTED_DATE = re.compile(r'(?<![\d.])\d{1,2}[./]\d{1,2}[./]\d{2,4}(?![\d.])')
_RU_DATE = re.compile(
    r'\b\d{1,2}\s+(?:январ|феврал|март|апрел|ма[йя]|июн|июл|август|сентябр|октябр|ноябр|декабр)[а-я]*\s+\d{4}\b',
    re.IGNORECASE,
)
_AMOUNT = r'(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d+)?|\d+(?:[.,]\d+)?)'
_CURRENCY_UNIT = r'(?:₽|руб(?:\.|лей|ля|ль)?|RUB|USD|EUR|\$|€|₸|KZT)'
_MONEY_RANGE = re.compile(
    rf'(?<![\w-]){_AMOUNT}\s*(?:[-–—]|до|to)\s*{_AMOUNT}\s*{_CURRENCY_UNIT}',
    re.IGNORECASE,
)
_MONEY = re.compile(
    rf'(?<![\w-])(?:{_AMOUNT}\s*{_CURRENCY_UNIT}|[₽$€]\s*{_AMOUNT})',
    re.IGNORECASE,
)
_QUANTITY_UNIT = (
    r'(?:токен(?:ов|а)?|tokens?|дн(?:я|ей|ь)?|days?|час(?:а|ов)?|hours?|мин(?:ут[аы]?)?|minutes?|'
    r'сек(?:унд[аы]?)?|seconds?|мс|ms|KB|MB|GB|байт(?:ов)?|bytes?|символ(?:ов|а)?|chars?|'
    r'мес(?:яц(?:ев|а)?)?|months?|год(?:а|ов)?|years?|лет)\b'
)
_QUANTITY = re.compile(
    rf'(?<![\w-])\d+(?:[.,]\d+)?\s*(?:%|{_QUANTITY_UNIT})',
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Anchor:
    """Один нормализованный структурный якорь."""

    kind: AnchorKind
    value: str


@dataclass(frozen=True, slots=True)
class AnchorIndex:
    """Детерминированный упорядоченный набор якорей с признаком обрезки."""

    anchors: tuple[Anchor, ...] = ()
    total_found: int = 0
    truncated: bool = False

    def render_block(self) -> str:
        """Вернуть блок `[ANCHOR_INDEX]` для вставки в сводку сжатия."""
        lines = ['[ANCHOR_INDEX]']
        if not self.anchors:
            lines.append('- нет структурных якорей')
        else:
            lines.extend(f'- {anchor.kind}: {anchor.value}' for anchor in self.anchors)
        if self.truncated:
            omitted = max(0, self.total_found - len(self.anchors))
            lines.append(f'- ... опущено якорей: {omitted}')
        return '\n'.join(lines)


class AnchorIndexExtractor:
    """Извлекать и дедуплицировать структурные якоря из текста/сообщений.

    Порядок вывода стабилен: сначала категория (`uuid`, `entity`, `path`,
    `url`, `error_code`, `numeric`), затем значение по возрастанию. Лимиты
    (`max_anchors`, `max_anchor_chars`, `max_total_chars`) обрезают результат
    детерминированно и отражаются в `AnchorIndex.truncated`.
    """

    def __init__(
        self,
        *,
        max_anchors: int = DEFAULT_MAX_ANCHORS,
        max_anchor_chars: int = DEFAULT_MAX_ANCHOR_CHARS,
        max_total_chars: int = DEFAULT_MAX_TOTAL_CHARS,
    ) -> None:
        """Задать пределы размера индекса.

        Raises:
            ValueError: Если лимиты не положительные.
        """
        if max_anchors <= 0:
            raise ValueError('max_anchors должен быть положительным')
        if max_anchor_chars <= 0:
            raise ValueError('max_anchor_chars должен быть положительным')
        if max_total_chars <= 0:
            raise ValueError('max_total_chars должен быть положительным')
        self.max_anchors = max_anchors
        self.max_anchor_chars = max_anchor_chars
        self.max_total_chars = max_total_chars

    def extract(self, source: str | Iterable[Any] | Mapping[str, Any] | None) -> AnchorIndex:
        """Построить индекс из строки, сообщения или последовательности сообщений."""
        collected: dict[AnchorKind, set[str]] = {kind: set() for kind in _ANCHOR_KIND_ORDER}
        for text in _source_texts(source):
            self._collect_text(text, collected)
        candidates = [
            anchor
            for kind in _ANCHOR_KIND_ORDER
            for anchor in (Anchor(kind=kind, value=value) for value in sorted(collected[kind]))
        ]
        total_found = len(candidates)
        limited = candidates[: self.max_anchors]
        selected: list[Anchor] = []
        used = len('[ANCHOR_INDEX]\n') + len('- ... опущено якорей: 99999\n') + 16
        for anchor in limited:
            line_cost = len(f'- {anchor.kind}: {anchor.value}\n')
            if used + line_cost > self.max_total_chars:
                break
            selected.append(anchor)
            used += line_cost
        truncated = len(selected) < total_found
        return AnchorIndex(anchors=tuple(selected), total_found=total_found, truncated=truncated)

    def _collect_text(self, text: str, collected: dict[AnchorKind, set[str]]) -> None:
        """Извлечь якоря одного текстового фрагмента, не дублируя пересечения."""
        spans: list[tuple[int, int]] = []
        self._collect_entities(text, collected, spans)
        self._collect_paths(text, collected, spans)
        self._collect_urls(text, collected, spans)
        self._collect_error_codes(text, collected, spans)
        self._collect_numeric(text, collected, spans)

    def _add(
        self,
        collected: dict[AnchorKind, set[str]],
        spans: list[tuple[int, int]],
        kind: AnchorKind,
        value: str,
        start: int,
        end: int,
    ) -> None:
        """Нормализовать, дедуплицировать и запомнить якорь с его диапазоном."""
        normalized = _normalize_value(value, kind=kind, max_chars=self.max_anchor_chars)
        if not normalized:
            return
        collected[kind].add(normalized)
        spans.append((start, end))

    def _collect_entities(
        self,
        text: str,
        collected: dict[AnchorKind, set[str]],
        spans: list[tuple[int, int]],
    ) -> None:
        """Извлечь именованные сущности (`proposal_id=...`) и голые UUID."""
        for match in _ENTITY.finditer(text):
            label_end = match.start(1) - match.start()
            label = match.group(0)[:label_end].strip().rstrip('"\' :=').lower()
            cleaned = match.group(1).rstrip('.,;:)')
            self._add(collected, spans, 'entity', f'{label}={cleaned}', match.start(), match.end())
        for match in _UUID.finditer(text):
            if _overlaps(match.start(), match.end(), spans):
                continue
            self._add(collected, spans, 'uuid', match.group(0).lower(), match.start(), match.end())

    def _collect_paths(
        self,
        text: str,
        collected: dict[AnchorKind, set[str]],
        spans: list[tuple[int, int]],
    ) -> None:
        """Извлечь VFS-пути и S3-ключи памяти/skills/input."""
        for pattern in (_PATH, _S3_KEY):
            for match in pattern.finditer(text):
                value = match.group(0).rstrip('.,;:)')
                if value:
                    self._add(collected, spans, 'path', value, match.start(), match.end())

    def _collect_urls(
        self,
        text: str,
        collected: dict[AnchorKind, set[str]],
        spans: list[tuple[int, int]],
    ) -> None:
        """Извлечь http(s)-URL, отбросив хвостовую пунктуацию."""
        for match in _URL.finditer(text):
            value = match.group(0).rstrip('.,;:!?')
            while value.endswith(')') and value.count(')') > value.count('('):
                value = value[:-1]
            self._add(collected, spans, 'url', value, match.start(), match.end())

    def _collect_error_codes(
        self,
        text: str,
        collected: dict[AnchorKind, set[str]],
        spans: list[tuple[int, int]],
    ) -> None:
        """Извлечь `error_code`-присваивания и прочие snake_case-коды."""
        for match in _ERROR_ASSIGNMENT.finditer(text):
            self._add(collected, spans, 'error_code', match.group(1).lower(), match.start(), match.end())
        for match in _SNAKE_CODE.finditer(text):
            if _overlaps(match.start(), match.end(), spans):
                continue
            self._add(collected, spans, 'error_code', match.group(0), match.start(), match.end())

    def _collect_numeric(
        self,
        text: str,
        collected: dict[AnchorKind, set[str]],
        spans: list[tuple[int, int]],
    ) -> None:
        """Извлечь даты, суммы, вилки и числовые ограничения с единицами."""
        for pattern in (_ISO_DATE, _DOTTED_DATE, _RU_DATE, _MONEY_RANGE, _MONEY, _QUANTITY):
            for match in pattern.finditer(text):
                if _overlaps(match.start(), match.end(), spans):
                    continue
                self._add(collected, spans, 'numeric', match.group(0), match.start(), match.end())


def _overlaps(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    """Проверить пересечение диапазона с уже извлечёнными якорями."""
    return any(start < span_end and end > span_start for span_start, span_end in spans)


def _normalize_value(value: str, *, kind: AnchorKind, max_chars: int) -> str:
    """Нормализовать пробелы/края значения и детерминированно обрезать длину."""
    normalized = ' '.join(value.split())
    if kind in {'path', 'url', 'entity'}:
        normalized = normalized.rstrip('.,;:')
    if not normalized:
        return ''
    if len(normalized) > max_chars:
        if max_chars <= 1:
            return normalized[:max_chars]
        return f'{normalized[: max_chars - 1]}…'
    return normalized


def _source_texts(source: str | Iterable[Any] | Mapping[str, Any] | None) -> list[str]:
    """Преобразовать вход в плоские текстовые фрагменты сообщений."""
    if source is None:
        return []
    if isinstance(source, str):
        return [source]
    if isinstance(source, Mapping) or hasattr(source, 'content'):
        return [_message_text(source)]
    return [_message_text(item) for item in source]


def _message_text(item: Any) -> str:
    """Извлечь весь текстовый и структурный контент одного сообщения."""
    if isinstance(item, str):
        return item
    if isinstance(item, Mapping):
        content = item.get('content')
        name = item.get('name')
        tool_call_id = item.get('tool_call_id')
        tool_calls = item.get('tool_calls')
    else:
        content = getattr(item, 'content', '')
        name = getattr(item, 'name', None)
        tool_call_id = getattr(item, 'tool_call_id', None)
        tool_calls = getattr(item, 'tool_calls', None)
    parts: list[str] = []
    parts.append(_content_text(content))
    if isinstance(name, str) and name:
        parts.append(name)
    if isinstance(tool_call_id, str) and tool_call_id:
        parts.append(tool_call_id)
    if tool_calls:
        parts.append(json.dumps(tool_calls, ensure_ascii=False, sort_keys=True, default=str))
    return '\n'.join(part for part in parts if part)


def _content_text(content: Any) -> str:
    """Сериализовать строковый или блочный контент сообщения без потери URL/путей."""
    if content is None:
        return ''
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        return '\n'.join(_content_text(block) for block in content)
    if isinstance(content, Mapping):
        return json.dumps(content, ensure_ascii=False, sort_keys=True, default=str)
    return str(content)


def extract_anchor_index(
    source: str | Iterable[Any] | Mapping[str, Any] | None,
    *,
    max_anchors: int = DEFAULT_MAX_ANCHORS,
    max_anchor_chars: int = DEFAULT_MAX_ANCHOR_CHARS,
    max_total_chars: int = DEFAULT_MAX_TOTAL_CHARS,
) -> AnchorIndex:
    """Публичная точка входа: извлечь детерминированный индекс якорей."""
    return AnchorIndexExtractor(
        max_anchors=max_anchors,
        max_anchor_chars=max_anchor_chars,
        max_total_chars=max_total_chars,
    ).extract(source)
