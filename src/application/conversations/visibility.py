"""Единый источник правил видимости разговоров и служебных запусков.

Пользовательские чтения не показывают скрытые разговоры и служебный вход
системных запусков; SQL-адаптеры, in-memory двойники и сценарии выводят
фильтры из этих констант, чтобы правила не расходились между слоями.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

#: Вид обычного пользовательского чата.
CONVERSATION_KIND_CHAT = 'chat'

#: Скрытый разговор фонового исследования (виден задаче, не списку чатов).
CONVERSATION_KIND_RESEARCH = 'research'

#: Скрытый разговор фоновой задачи саб-агента.
CONVERSATION_KIND_SUBAGENT = 'subagent'

#: Виды разговоров, скрытые от пользовательских списков, ссылок и удаления.
HIDDEN_CONVERSATION_KINDS: frozenset[str] = frozenset({CONVERSATION_KIND_RESEARCH, CONVERSATION_KIND_SUBAGENT})

#: Классы запусков, исполняемые в скрытом разговоре фоновой задачи.
BACKGROUND_EXECUTION_CLASSES: frozenset[str] = frozenset({'subagent'})

#: Служебные классы запусков: вход скрыт, но ответ ассистента виден в чате.
SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP = 'subagent_followup'
SYSTEM_ORIGIN_EXECUTION_CLASSES: frozenset[str] = frozenset({SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP})

#: Ключ metadata сообщения, помечающий служебный вход системного запуска.
SYSTEM_ORIGIN_METADATA_KEY = 'origin'

#: Белый список поиска по заголовку: `research` намеренно ищется, `subagent` — нет.
SEARCH_CONVERSATION_KINDS: frozenset[str] = frozenset({CONVERSATION_KIND_CHAT, CONVERSATION_KIND_RESEARCH})

#: Классы, скрытые из пользовательской истории запусков (`ListRunsQuery`).
USER_RUN_LIST_EXCLUDED_CLASSES: frozenset[str] = frozenset(
    {'research', 'speculative_fork'} | BACKGROUND_EXECUTION_CLASSES | SYSTEM_ORIGIN_EXECUTION_CLASSES
)

#: Классы, исключённые из окна обоих кураторов: `subagent_followup` остаётся
#: (нужен финальный ответ продолжения), но его служебный вход отфильтрован.
CURATION_EXCLUDED_EXECUTION_CLASSES: frozenset[str] = frozenset(
    {'research', 'speculative_fork'} | BACKGROUND_EXECUTION_CLASSES
)

#: Классы, не считающиеся пользовательской активностью для event-триггеров.
TRIGGER_EXCLUDED_EXECUTION_CLASSES: frozenset[str] = frozenset(
    {'scheduled', 'speculative_fork'} | BACKGROUND_EXECUTION_CLASSES | SYSTEM_ORIGIN_EXECUTION_CLASSES
)


def conversation_kind_for(execution_class: str) -> str:
    """Вернуть вид разговора для запуска: фон скрыт, остальные наследуют `chat`."""
    if execution_class in BACKGROUND_EXECUTION_CLASSES:
        return CONVERSATION_KIND_SUBAGENT
    if execution_class == CONVERSATION_KIND_RESEARCH:
        return CONVERSATION_KIND_RESEARCH
    return CONVERSATION_KIND_CHAT


def is_system_origin_metadata(metadata: Mapping[str, Any] | None) -> bool:
    """Проверить, помечает ли metadata служебный вход системного запуска."""
    if not isinstance(metadata, Mapping):
        return False
    origin = metadata.get(SYSTEM_ORIGIN_METADATA_KEY)
    return isinstance(origin, str) and origin in SYSTEM_ORIGIN_EXECUTION_CLASSES


def is_system_origin_message(role: str, metadata: Mapping[str, Any] | None) -> bool:
    """Служебный вход скрывается только у роли пользователя, ответ остаётся видимым."""
    return role == 'user' and is_system_origin_metadata(metadata)


def is_hidden_conversation_kind(conversation_kind: str) -> bool:
    """Входит ли вид разговора в скрытый набор."""
    return conversation_kind in HIDDEN_CONVERSATION_KINDS


__all__ = [
    'BACKGROUND_EXECUTION_CLASSES',
    'CONVERSATION_KIND_CHAT',
    'CONVERSATION_KIND_RESEARCH',
    'CONVERSATION_KIND_SUBAGENT',
    'CURATION_EXCLUDED_EXECUTION_CLASSES',
    'HIDDEN_CONVERSATION_KINDS',
    'SEARCH_CONVERSATION_KINDS',
    'SYSTEM_ORIGIN_EXECUTION_CLASSES',
    'SYSTEM_ORIGIN_METADATA_KEY',
    'SYSTEM_ORIGIN_SUBAGENT_FOLLOWUP',
    'TRIGGER_EXCLUDED_EXECUTION_CLASSES',
    'USER_RUN_LIST_EXCLUDED_CLASSES',
    'conversation_kind_for',
    'is_hidden_conversation_kind',
    'is_system_origin_message',
    'is_system_origin_metadata',
]
