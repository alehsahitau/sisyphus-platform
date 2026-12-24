"""Канонические имена схем PostgreSQL слоя LangGraph.

Схема LangGraph одна — `langgraph`: копии таблиц в `public` запрещены
(startup fail-closed, миграция `183` и maintenance `040`). Имя не настраивается
через env/TOML, иначе DSN, readiness, release-гранты и SQL-поддержка разошлись
бы между собой. `public` остаётся только списком legacy-очисток и хвостом
`search_path` для расширений.
"""

from __future__ import annotations

from typing import Final

__all__ = [
    'LANGGRAPH_CLEANUP_SCHEMAS',
    'LANGGRAPH_SCHEMA',
    'LANGGRAPH_SEARCH_PATH',
    'PUBLIC_SCHEMA',
]

#: Единственная рабочая схема таблиц LangGraph.
LANGGRAPH_SCHEMA: Final[str] = 'langgraph'

#: Публичная схема: расширения/общие типы и legacy-копии под очистку.
PUBLIC_SCHEMA: Final[str] = 'public'

#: Значение `-c search_path=...`, которое runtime выставляет для LangGraph.
LANGGRAPH_SEARCH_PATH: Final[str] = f'{LANGGRAPH_SCHEMA},{PUBLIC_SCHEMA}'

#: Схемы, где ищем legacy-копии LangGraph при удалении/retention. Рабочая
#: только первая; вторая не должна содержать таблиц LangGraph.
LANGGRAPH_CLEANUP_SCHEMAS: Final[tuple[str, ...]] = (LANGGRAPH_SCHEMA, PUBLIC_SCHEMA)
