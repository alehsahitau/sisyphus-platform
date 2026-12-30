"""Контракт ручного сжатия `/compact [focus]` и снимка окна контекста.

Модуль не зависит от UI, LangChain и БД: парсер/форматтер используется и на
стороне композера (распознать одиночный `/compact [focus]` и приклеить его к
следующему обычному ходу), и на входе исполнителя (снять заголовок `/compact`
перед отправкой модели и передать директиву в `configurable`).

Инварианты:
    * неизвестные метрики (`input_tokens`, `context_window`, `cache_read_tokens`)
      хранятся как `None` и никогда не подменяются нулём; явный `cache_read=0`
      от провайдера сохраняется как `0`;
    * текст `focus` не попадает в payload событий, логи и метрики — наружу
      идёт только булев флаг `focus_applied`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

__all__ = [
    'MAX_COMPACTION_FOCUS_CHARS',
    'CompactionOutcome',
    'CompactionResult',
    'ContextSnapshot',
    'ParsedCompactPrompt',
    'format_compact_prompt',
    'normalize_compaction_focus',
    'parse_compact_prompt',
]

#: Предел длины пользовательского фокуса сжатия в символах после нормализации.
MAX_COMPACTION_FOCUS_CHARS: Final[int] = 300

#: Заголовок `/compact` в начале первой строки (без ложного совпадения с `/compact_foo`).
_COMPACT_HEADER_RE = re.compile(r'^/compact(?:[ \t]+(.*))?$', re.IGNORECASE)

#: Управляющие символы C0/C1 (включая `\r`, `\n`, `\t`, DEL) заменяются пробелом.
_CONTROL_CHARS_RE = re.compile(r'[\x00-\x1f\x7f-\x9f]+')


class CompactionOutcome(StrEnum):
    """Закрытый каталог исходов ручного сжатия истории хода."""

    COMPACTED = 'compacted'
    SKIPPED_SHORT_HISTORY = 'skipped_short_history'
    SKIPPED_DUPLICATE = 'skipped_duplicate'
    SKIPPED_UNSAFE_BOUNDARY = 'skipped_unsafe_boundary'
    FAILED = 'failed'


_OUTCOME_VALUES: Final[frozenset[str]] = frozenset(item.value for item in CompactionOutcome)


def normalize_compaction_focus(raw: str | None) -> tuple[str | None, bool]:
    """Нормализовать пользовательский фокус в одну строку с лимитом длины.

    Args:
        raw: Сырой текст фокуса (может содержать переносы или управляющие символы).

    Returns:
        Пара `(focus, truncated)`. Пустая строка после очистки даёт `(None, False)`.
    """
    if not isinstance(raw, str):
        return None, False
    cleaned = ' '.join(_CONTROL_CHARS_RE.sub(' ', raw).split())
    if not cleaned:
        return None, False
    if len(cleaned) <= MAX_COMPACTION_FOCUS_CHARS:
        return cleaned, False
    trimmed = cleaned[:MAX_COMPACTION_FOCUS_CHARS].rstrip()
    return (trimmed or None), True


@dataclass(frozen=True, slots=True)
class ParsedCompactPrompt:
    """Результат разбора пользовательского текста на префикс `/compact [focus]`."""

    is_compact: bool
    focus: str | None
    body: str
    standalone: bool
    focus_truncated: bool = False


def parse_compact_prompt(text: str) -> ParsedCompactPrompt:
    r"""Распознать первую строку `/compact [focus]` и отделить тело обычного хода.

    Форматы:
        * `'/compact'` или `'/compact <focus>'` → `is_compact=True, standalone=True, body=''`;
        * `'/compact [focus]\n<обычный запрос>'` → `is_compact=True, standalone=False, body=<обычный запрос>`;
        * любой другой текст (включая `'/compact_foo ...'`) → `is_compact=False, body=text`.
    """
    if not isinstance(text, str):
        return ParsedCompactPrompt(is_compact=False, focus=None, body='', standalone=False)
    first_line, separator, rest = text.partition('\n')
    header = first_line.rstrip('\r').lstrip()
    match = _COMPACT_HEADER_RE.match(header)
    if match is None:
        return ParsedCompactPrompt(is_compact=False, focus=None, body=text, standalone=False)
    focus, truncated = normalize_compaction_focus(match.group(1))
    if not separator:
        return ParsedCompactPrompt(
            is_compact=True,
            focus=focus,
            body='',
            standalone=True,
            focus_truncated=truncated,
        )
    body = rest.lstrip('\r\n')
    if not body.strip():
        return ParsedCompactPrompt(
            is_compact=True,
            focus=focus,
            body='',
            standalone=True,
            focus_truncated=truncated,
        )
    return ParsedCompactPrompt(
        is_compact=True,
        focus=focus,
        body=body,
        standalone=False,
        focus_truncated=truncated,
    )


def format_compact_prompt(body: str, *, focus: str | None = None) -> str:
    r"""Собрать переносимый текст хода с первой строкой `/compact [focus]`.

    Args:
        body: Непустой текст обычного хода пользователя.
        focus: Необязательный фокус сжатия; переносы схлопываются в одну строку.

    Returns:
        Текст вида `'/compact [focus]\n<body>'`, обратимый `parse_compact_prompt`.

    Raises:
        ValueError: Если `body` пуст или состоит только из пробелов.
    """
    clean_body = body.lstrip('\r\n')
    if not clean_body.strip():
        raise ValueError('Нельзя собрать /compact-запрос без текста хода')
    normalized_focus, _ = normalize_compaction_focus(focus)
    header = f'/compact {normalized_focus}' if normalized_focus else '/compact'
    return f'{header}\n{clean_body}'


def _positive_int_or_none(value: Any) -> int | None:
    """Вернуть положительное целое или `None` (bool и `<= 0` считаются неизвестными)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _non_negative_int_or_none(value: Any) -> int | None:
    """Вернуть неотрицательное целое или `None` (явный `0` сохраняется)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


@dataclass(frozen=True, slots=True)
class CompactionResult:
    """Машинный исход ручного сжатия без пользовательского текста фокуса."""

    status: CompactionOutcome
    focus_applied: bool = False
    messages_compacted: int = 0
    error_code: str | None = None

    def to_payload(self) -> dict[str, Any]:
        """Сериализовать исход для `run.terminal.context.compaction`."""
        payload: dict[str, Any] = {
            'status': self.status.value,
            'focus_applied': bool(self.focus_applied),
        }
        if self.messages_compacted > 0:
            payload['messages_compacted'] = int(self.messages_compacted)
        if self.error_code:
            payload['error_code'] = self.error_code
        return payload

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any] | None) -> CompactionResult | None:
        """Восстановить исход сжатия из JSON-словаря события."""
        if not isinstance(raw, Mapping):
            return None
        status_raw = raw.get('status')
        if not isinstance(status_raw, str) or status_raw not in _OUTCOME_VALUES:
            return None
        focus_applied = bool(raw.get('focus_applied', False))
        compacted = _non_negative_int_or_none(raw.get('messages_compacted')) or 0
        raw_error = raw.get('error_code')
        error_code = str(raw_error).strip() if isinstance(raw_error, str) and raw_error.strip() else None
        return cls(
            status=CompactionOutcome(status_raw),
            focus_applied=focus_applied,
            messages_compacted=compacted,
            error_code=error_code,
        )


@dataclass(frozen=True, slots=True)
class ContextSnapshot:
    """Последняя достоверная оценка контекста корневой модели и исход сжатия.

    Не смешивается с накопленным расходом запуска (`run.terminal.usage`).
    """

    input_tokens: int | None = None
    context_window: int | None = None
    cache_read_tokens: int | None = None
    provider: str = ''
    model: str = ''
    compaction: CompactionResult | None = None

    def has_any_data(self) -> bool:
        """Есть ли хоть одно известное измерение контекста или исход сжатия."""
        return (
            self.input_tokens is not None
            or self.context_window is not None
            or self.cache_read_tokens is not None
            or self.compaction is not None
        )

    def fill_percent(self) -> int | None:
        """Заполнение окна в процентах (`0..100`), либо `None` при неизвестной части."""
        if self.input_tokens is None or self.context_window is None or self.context_window <= 0:
            return None
        return min(100, max(0, round(self.input_tokens * 100 / self.context_window)))

    def to_payload(self) -> dict[str, Any]:
        """Сериализовать снимок в JSON-словарь `RunContextPayload`."""
        payload: dict[str, Any] = {
            'input_tokens': _positive_int_or_none(self.input_tokens),
            'context_window': _positive_int_or_none(self.context_window),
            'cache_read_tokens': _non_negative_int_or_none(self.cache_read_tokens),
        }
        if self.provider:
            payload['provider'] = self.provider
        if self.model:
            payload['model'] = self.model
        if self.compaction is not None:
            payload['compaction'] = self.compaction.to_payload()
        return payload

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any] | None) -> ContextSnapshot | None:
        """Восстановить `ContextSnapshot` из `run.terminal.context`."""
        if not isinstance(raw, Mapping):
            return None
        snapshot = cls(
            input_tokens=_positive_int_or_none(raw.get('input_tokens')),
            context_window=_positive_int_or_none(raw.get('context_window')),
            cache_read_tokens=_non_negative_int_or_none(raw.get('cache_read_tokens')),
            provider=str(raw.get('provider') or '').strip(),
            model=str(raw.get('model') or '').strip(),
            compaction=CompactionResult.from_payload(
                raw.get('compaction') if isinstance(raw.get('compaction'), Mapping) else None
            ),
        )
        return snapshot if snapshot.has_any_data() or snapshot.model else None
