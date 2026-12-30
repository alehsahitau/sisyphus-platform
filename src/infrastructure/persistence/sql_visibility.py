"""SQL-фрагменты видимости разговоров и сообщений для статических запросов.

Значения приходят только из `application.conversations.visibility`; здесь они
превращаются в SQL-литералы один раз, чтобы запросы PostgreSQL и контрактные
проверки использовали тот же набор видов и классов, что и in-memory двойники.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, LiteralString, cast

from src.application.conversations.visibility import (
    CURATION_EXCLUDED_EXECUTION_CLASSES,
    SEARCH_CONVERSATION_KINDS,
    SYSTEM_ORIGIN_EXECUTION_CLASSES,
    SYSTEM_ORIGIN_METADATA_KEY,
    TRIGGER_EXCLUDED_EXECUTION_CLASSES,
    USER_RUN_LIST_EXCLUDED_CLASSES,
)

if TYPE_CHECKING:
    from collections.abc import Iterable


def sql_string_literals(values: Iterable[str]) -> str:
    """Собрать доверенные строковые константы в SQL-список в одинарных кавычках."""
    return ', '.join("'" + value.replace("'", "''") + "'" for value in sorted(values))


SEARCH_CONVERSATION_KINDS_SQL: LiteralString = cast('LiteralString', sql_string_literals(SEARCH_CONVERSATION_KINDS))
SYSTEM_ORIGIN_EXECUTION_CLASSES_SQL: LiteralString = cast(
    'LiteralString', sql_string_literals(SYSTEM_ORIGIN_EXECUTION_CLASSES)
)
CURATION_EXCLUDED_EXECUTION_CLASSES_SQL: LiteralString = cast(
    'LiteralString', sql_string_literals(CURATION_EXCLUDED_EXECUTION_CLASSES)
)
USER_RUN_LIST_EXCLUDED_CLASSES_SQL: LiteralString = cast(
    'LiteralString', sql_string_literals(USER_RUN_LIST_EXCLUDED_CLASSES)
)
TRIGGER_EXCLUDED_EXECUTION_CLASSES_SQL: LiteralString = cast(
    'LiteralString', sql_string_literals(TRIGGER_EXCLUDED_EXECUTION_CLASSES)
)


def visible_message_predicate(alias: str = '') -> LiteralString:
    """Условие, скрывающее служебный пользовательский вход системного запуска."""
    if alias and not alias.isidentifier():
        raise ValueError('alias должен быть SQL-идентификатором')
    prefix = f'{alias}.' if alias else ''
    predicate = (
        f"NOT ({prefix}role = 'user' AND "
        f"COALESCE({prefix}metadata->>'{SYSTEM_ORIGIN_METADATA_KEY}', '') "
        f'IN ({SYSTEM_ORIGIN_EXECUTION_CLASSES_SQL}))'
    )
    # Предикат собран только из статических констант модуля, пользовательский
    # ввод в него не попадает; LiteralString сохраняет контракт psycopg.
    return cast('LiteralString', predicate)


#: Готовый предикат для выборок с единственным алиасом сообщений `m`.
VISIBLE_MESSAGE_PREDICATE_M: LiteralString = visible_message_predicate('m')

__all__ = [
    'CURATION_EXCLUDED_EXECUTION_CLASSES_SQL',
    'SEARCH_CONVERSATION_KINDS_SQL',
    'SYSTEM_ORIGIN_EXECUTION_CLASSES_SQL',
    'TRIGGER_EXCLUDED_EXECUTION_CLASSES_SQL',
    'USER_RUN_LIST_EXCLUDED_CLASSES_SQL',
    'VISIBLE_MESSAGE_PREDICATE_M',
    'sql_string_literals',
    'visible_message_predicate',
]
