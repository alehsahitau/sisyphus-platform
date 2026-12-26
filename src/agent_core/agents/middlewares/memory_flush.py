"""Тихий pre-compaction flush неподтверждённых заметок сессии в inbox памяти.

Слой `agent_core` не знает о S3/PostgreSQL: он формирует детерминированную
компактную заметку из сжимаемых сообщений и передаёт её узкому порту
`MemoryFlushPort`. Адаптер в infrastructure пишет заметку через
`MemoryInboxService.add_note` (owner/user_id из configurable, сканер и лимит
inbox), поэтому сбой или выключенная память не отменяют ход.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from src.agent_core.agents.middlewares.anchor_index import extract_anchor_index

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    'MemoryFlushPort',
    'MemoryFlushRequest',
    'build_memory_flush_note',
]

_SYNTHETIC_SOURCES = frozenset({'summarization', 'rubric_grader'})
_DEFAULT_MAX_NOTE_CHARS = 1800
_MAX_USER_SNIPPETS = 3
_MAX_ASSISTANT_SNIPPETS = 2
_MAX_SNIPPET_CHARS = 360


@dataclass(frozen=True, slots=True)
class MemoryFlushRequest:
    """Запрос тихого flush: только безопасные метаданные и готовая заметка."""

    user_id: str
    note: str
    run_id: str | None = None
    thread_id: str | None = None


@runtime_checkable
class MemoryFlushPort(Protocol):
    """Узкий порт записи pre-compaction заметки в inbox владельца.

    Реализация обязана сама проверять owner (`request.user_id`), политику
    памяти, сканер и лимит inbox, возвращать `False` при отказе/выключенной
    памяти и не ронять вызывающий run исключением.
    """

    async def flush(self, request: MemoryFlushRequest) -> bool:
        """Записать заметку; `True` — заметка принята в inbox."""
        ...


def build_memory_flush_note(
    messages: Iterable[Any] | None,
    *,
    run_id: str | None = None,
    max_chars: int = _DEFAULT_MAX_NOTE_CHARS,
) -> str:
    """Собрать детерминированную компактную заметку из сжимаемых сообщений.

    Заметка не является фактом памяти: она лишь даёт куратору выдержки
    пользовательских сообщений, последних ответов ассистента и структурные
    якоря. Пустой результат означает, что flush не нужен (нечего сохранять).
    """
    if max_chars <= 0:
        raise ValueError('max_chars должен быть положительным')
    items = list(messages or ())
    users = [text for text in (_plain_text(item) for item in items if _is_real_human(item)) if text]
    assistants = [
        text for text in (_plain_text(item) for item in items if _is_assistant_summary_candidate(item)) if text
    ]
    users = [_clip(text, _MAX_SNIPPET_CHARS) for text in users[-_MAX_USER_SNIPPETS:]]
    assistants = [_clip(text, _MAX_SNIPPET_CHARS) for text in assistants[-_MAX_ASSISTANT_SNIPPETS:]]
    anchors = extract_anchor_index(items, max_anchors=40, max_total_chars=1200)
    anchor_block = anchors.render_block() if anchors.anchors else ''
    if not users and not assistants and not anchor_block:
        return ''
    header = 'Заметка перед сжатием контекста (неподтверждённые выдержки сессии, не факт памяти'
    run_suffix = f', run={run_id.strip()}' if isinstance(run_id, str) and run_id.strip() else ''
    header = f'{header}{run_suffix})'
    lines = [header]
    lines.extend(f'Пользователь: {text}' for text in users)
    lines.extend(f'Ассистент: {text}' for text in assistants)
    if anchor_block:
        lines.append(anchor_block)
    note = '\n'.join(lines)
    if len(note) > max_chars:
        note = note[:max_chars].rstrip()
    return note


def _is_real_human(item: Any) -> bool:
    """Отличить пользовательское сообщение от сводки/грейдера/служебного."""
    role = _role(item)
    if role != 'human':
        return False
    return _lc_source(item) not in _SYNTHETIC_SOURCES


def _is_assistant_summary_candidate(item: Any) -> bool:
    """Взять финальный текст ассистента без tool calls и синтетических меток."""
    if _role(item) != 'ai':
        return False
    if _lc_source(item) in _SYNTHETIC_SOURCES:
        return False
    if isinstance(item, Mapping):
        return not item.get('tool_calls')
    return not getattr(item, 'tool_calls', None)


def _role(item: Any) -> str:
    """Вернуть `human`/`ai`/`tool`/... без импорта langchain в pure-модуль."""
    if isinstance(item, str):
        return ''
    if isinstance(item, Mapping):
        raw = str(item.get('role') or item.get('type') or '').lower()
    else:
        raw = str(getattr(item, 'type', None) or type(item).__name__).lower()
    if raw in {'human', 'humanmessage', 'user'}:
        return 'human'
    if raw in {'ai', 'aimessage', 'assistant'}:
        return 'ai'
    return raw


def _lc_source(item: Any) -> str | None:
    """Прочитать `additional_kwargs['lc_source']` у сообщения или словаря."""
    extra = item.get('additional_kwargs') if isinstance(item, Mapping) else getattr(item, 'additional_kwargs', None)
    if not isinstance(extra, Mapping):
        return None
    value = extra.get('lc_source')
    return value if isinstance(value, str) else None


def _plain_text(item: Any) -> str:
    """Извлечь читаемый текст сообщения (без JSON-дампов метаданных)."""
    content = item.get('content') if isinstance(item, Mapping) else getattr(item, 'content', '')
    return _content_text(content)


def _content_text(content: Any) -> str:
    """Склеить строковые и текстовые блоки контента в одну строку."""
    if content is None:
        return ''
    if isinstance(content, str):
        return _clip(' '.join(content.split()), _MAX_SNIPPET_CHARS)
    if isinstance(content, (list, tuple)):
        parts = [_content_text(block) for block in content]
        return _clip(' '.join(part for part in parts if part), _MAX_SNIPPET_CHARS)
    if isinstance(content, Mapping):
        if content.get('type') == 'text' and isinstance(content.get('text'), str):
            return _clip(' '.join(content['text'].split()), _MAX_SNIPPET_CHARS)
        return ''
    return _clip(' '.join(str(content).split()), _MAX_SNIPPET_CHARS)


def _clip(text: str, limit: int) -> str:
    """Детерминированно ограничить длину фрагмента символом многоточия."""
    if len(text) <= limit:
        return text
    if limit <= 1:
        return text[:limit]
    return f'{text[: limit - 1]}…'
