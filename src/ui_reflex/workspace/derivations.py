"""Чистые производные рабочей области: фильтры и разбиение загруженных окон.

Правила отделены от Reflex, чтобы одно и то же поведение использовали состояние
(backend-only представления), проекция (нормализованный текст) и тесты без
поднятия приложения. Сеть, локаль и `rx.State` здесь не нужны: вход — уже
загруженные строки, выход — новые списки, источник не мутируется.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    'MEMORY_FILTERS',
    'filter_conversations',
    'filter_memories',
    'filter_review_items',
    'fold_text',
    'normalize_memory_filter',
    'partition_memories',
]

type Row = dict[str, str]

#: Допустимые значения фильтра памяти. Неизвестное значение клиента не меняет
#: выбор: фильтр — это представление уже загруженного списка, а не запрос.
MEMORY_FILTERS: tuple[str, ...] = ('all', 'candidates', 'accepted')


def fold_text(value: str) -> str:
    """Нормализовать пользовательский текст для поиска без учёта регистра.

    `casefold` — серверная норма; клиент фильтрует по уже свёрнутому полю
    строки, поэтому регистр и пробелы по краям не могут дать другой результат.
    """
    return str(value or '').strip().casefold()


def normalize_memory_filter(value: str | list[str]) -> str | None:
    """Привести значение фильтра из клиента к известному; иначе `None`.

    `rx.tabs` присылает строку, `rx.segmented_control` — `str | list[str]`,
    поэтому список нормализуется до одного значения. Неизвестный вариант не
    должен молчаливо сбрасывать выбор владельца на «все».
    """
    candidate = str((value[0] if isinstance(value, list) and value else value) or '').strip().lower()
    return candidate if candidate in MEMORY_FILTERS else None


def filter_conversations(items: Sequence[Row], query: str) -> list[Row]:
    """Разговоры, в названии которых есть поисковый запрос.

    Поиск идёт по уже загруженному окну списка: отдельного запроса в БД нет,
    поэтому «Показать ещё» расширяет область поиска, а не сужает её. Пустой
    запрос возвращает копию окна: изменение результата не меняет источник.
    """
    folded = fold_text(query)
    if not folded:
        return list(items)
    return [item for item in items if folded in str(item.get('title', '')).casefold()]


def filter_memories(items: Sequence[Row], filter_key: str) -> list[Row]:
    """Записи выбранного фильтра; источник не меняется.

    `accepted` исключает историю намеренно: это текущие подтверждённые
    предпочтения, а прошлые ревизии видны в `all` и в переключателе истории.
    """
    if filter_key == 'candidates':
        return [item for item in items if item.get('is_candidate') == '1']
    if filter_key == 'accepted':
        return [item for item in items if item.get('is_candidate') != '1' and item.get('is_historical') != '1']
    return list(items)


def partition_memories(items: Sequence[Row], filter_key: str) -> tuple[list[Row], list[Row]]:
    """Разделить видимые записи на кандидатов и подтверждённые.

    Один проход по фильтру сохраняет общий порядок и гарантирует, что блоки
    «На подтверждение» и «Подтверждённые» не пересекаются.
    """
    visible = filter_memories(items, filter_key)
    candidates = [item for item in visible if item.get('is_candidate') == '1']
    confirmed = [item for item in visible if item.get('is_candidate') != '1']
    return candidates, confirmed


def active_runs(items: Sequence[Row]) -> list[Row]:
    """Запуски, которые ещё выполняются или ждут решения."""
    return [item for item in items if item.get('is_active') == '1']


def finished_runs(items: Sequence[Row]) -> list[Row]:
    """Терминальные запуски для блока результатов."""
    return [item for item in items if item.get('is_active') != '1']


def filter_review_items(items: Sequence[Row], proposal_id: str) -> list[Row]:
    """Предложения для экрана проверки: адресованное или вся очередь.

    Список читается из уже загруженной очереди владельца, поэтому чужой
    идентификатор не расширяет доступ: его просто нет в источнике.
    """
    if not proposal_id:
        return list(items)
    return [item for item in items if item.get('proposal_id') == proposal_id]
