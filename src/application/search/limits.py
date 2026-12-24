"""Общие пределы и типы веб-поиска.

Один источник значений для `SearchConfig`, `SearchPolicy`, схемы инструмента и
провайдеров: иначе схема, серверный гейт и движки расходятся в лимитах.
"""

from __future__ import annotations

from typing import Final, Literal, get_args

__all__ = [
    'DEFAULT_CIRCUIT_COOLDOWN_SEC',
    'DEFAULT_CIRCUIT_FAILURE_THRESHOLD',
    'DEFAULT_EXA_CALLS_PER_CONVERSATION',
    'DEFAULT_MAX_SEARCH_QUERY_CHARS',
    'DEFAULT_RESULTS_PER_CALL',
    'FRESHNESS_WINDOWS',
    'MAX_CIRCUIT_FAILURE_THRESHOLD',
    'MAX_EXA_CALLS_PER_CONVERSATION',
    'MAX_RESULTS_PER_CALL',
    'MAX_SEARCH_DOMAINS',
    'MAX_SEARCH_QUERY_CHARS',
    'MIN_SEARCH_QUERY_CHARS',
    'Freshness',
]

#: Допустимые окна свежести поиска.
Freshness = Literal['any', 'week', 'month', 'year']

#: Окна в порядке отображения/схемы; совпадают с `Freshness`.
FRESHNESS_WINDOWS: Final[tuple[str, ...]] = get_args(Freshness)

#: Верхняя граница поля запроса в схеме инструмента.
MAX_SEARCH_QUERY_CHARS: Final[int] = 2000

#: Минимальная серверная граница длины поискового запроса в конфиге.
MIN_SEARCH_QUERY_CHARS: Final[int] = 16

#: Предел длины запроса по умолчанию: проверяется до вызова провайдера.
DEFAULT_MAX_SEARCH_QUERY_CHARS: Final[int] = 300

#: Сколько результатов запрашивать и отдавать модели.
MAX_RESULTS_PER_CALL: Final[int] = 10
DEFAULT_RESULTS_PER_CALL: Final[int] = 10

#: Сколько доменов можно передать в одном поисковом запросе.
MAX_SEARCH_DOMAINS: Final[int] = 5

#: Квота Exa на разговор по умолчанию и её верхняя граница настройки.
DEFAULT_EXA_CALLS_PER_CONVERSATION: Final[int] = 6
MAX_EXA_CALLS_PER_CONVERSATION: Final[int] = 20

#: Порог серии неудач предохранителя и потолок настройки.
DEFAULT_CIRCUIT_FAILURE_THRESHOLD: Final[int] = 3
MAX_CIRCUIT_FAILURE_THRESHOLD: Final[int] = 20

#: Пауза открытого предохранителя по умолчанию, секунды.
DEFAULT_CIRCUIT_COOLDOWN_SEC: Final[float] = 600.0
