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
    'AUTONOMY_MODES',
    'MEMORY_TABS',
    'SKILL_AUTOMODE_CONFIDENCE_PRESETS',
    'SKILL_AUTOMODE_SCOPES',
    'SKILL_PROPOSAL_FILTERS',
    'SKILL_SCHEDULE_TYPES',
    'filter_conversations',
    'filter_review_items',
    'fold_text',
    'normalize_autonomy_mode',
    'normalize_memory_tab',
    'normalize_skill_proposal_filter',
    'normalize_skill_schedule_type',
]

type Row = dict[str, str]

#: Допустимые вкладки раздела памяти. Неизвестное значение клиента не меняет
#: выбор: вкладка — представление загруженных данных, а не запрос.
MEMORY_TABS: tuple[str, ...] = ('files', 'history', 'inbox', 'skills')

#: Фильтры списка предложений куратора скиллов; `all` — без фильтра.
SKILL_PROPOSAL_FILTERS: tuple[str, ...] = ('all', 'pending', 'applied', 'rejected', 'rolled_back')

#: Типы расписания, которые UI создаёт для `skill_curation`.
SKILL_SCHEDULE_TYPES: tuple[str, ...] = ('cron', 'interval')

#: Области auto-mode из доменного контракта.
SKILL_AUTOMODE_SCOPES: tuple[str, ...] = ('patches_only', 'create_and_patch')

#: Пресеты порога уверенности auto-mode; сервер принимает 0.5..0.99.
SKILL_AUTOMODE_CONFIDENCE_PRESETS: tuple[str, ...] = ('0.90', '0.85', '0.75')

#: Режимы автономии из прикладного контракта; UI не импортирует домен.
AUTONOMY_MODES: tuple[str, ...] = ('manual', 'high', 'unattended')


def fold_text(value: str) -> str:
    """Нормализовать пользовательский текст для поиска без учёта регистра.

    `casefold` — серверная норма; клиент фильтрует по уже свёрнутому полю
    строки, поэтому регистр и пробелы по краям не могут дать другой результат.
    """
    return str(value or '').strip().casefold()


def normalize_autonomy_mode(value: str | list[str]) -> str | None:
    """Привести значение сегментов к режиму автономии; неизвестное — `None`."""
    candidate = str((value[0] if isinstance(value, list) and value else value) or '').strip().lower()
    return candidate if candidate in AUTONOMY_MODES else None


def normalize_memory_tab(value: str | list[str]) -> str | None:
    """Привести значение вкладки памяти к известной; иначе `None`.

    `rx.tabs` присылает строку, `rx.segmented_control` — `str | list[str]`,
    поэтому список нормализуется до одного значения. Неизвестный вариант не
    должен молчаливо сбрасывать выбор владельца на «Файлы».
    """
    candidate = str((value[0] if isinstance(value, list) and value else value) or '').strip().lower()
    return candidate if candidate in MEMORY_TABS else None


def normalize_skill_proposal_filter(value: str | list[str]) -> str:
    """Привести фильтр предложений куратора к известному; иначе `all`."""
    candidate = str((value[0] if isinstance(value, list) and value else value) or '').strip().lower()
    return candidate if candidate in SKILL_PROPOSAL_FILTERS else 'all'


def normalize_skill_schedule_type(value: str | list[str]) -> str:
    """Привести тип расписания к `cron`/`interval`; иначе безопасный `cron`."""
    candidate = str((value[0] if isinstance(value, list) and value else value) or '').strip().lower()
    return candidate if candidate in SKILL_SCHEDULE_TYPES else 'cron'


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
