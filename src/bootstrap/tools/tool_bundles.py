"""Именованные bundles инструментов: один источник набора для агента.

Наборы задаются именами, а не индексами кортежа: добавление инструмента не
меняет порядок. `assistant` получает платформенный набор с файловой памятью,
support и research — строго ограниченные. Чтение памяти — активные файлы,
запись — одна заметка в inbox (`propose_memory_note`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ['BUNDLES', 'FILE_MEMORY_BUNDLES', 'select_bundle']


BUNDLES: dict[str, tuple[str, ...]] = {
    'assistant': (
        'fetch_public_document',
        'search_public_web',
        'search_memory',
        'propose_memory_note',
        'session_search',
    ),
    # Поддержка намеренно не получает память, профиль и веб-поиск.
    'support_assistant': (
        'search_product_docs',
        'get_run_diagnostics',
    ),
    # Системный агент исследования: только публичный веб и поиск диалогов, без памяти и записи.
    'research_assistant': (
        'fetch_public_document',
        'search_public_web',
        'session_search',
    ),
}


#: Совместимое имя единственного набора: старое разделение на v1-память удалено.
FILE_MEMORY_BUNDLES: dict[str, tuple[str, ...]] = BUNDLES


def select_bundle(tools: Mapping[str, Any], agent: str) -> tuple[Any, ...]:
    """Выбрать инструменты агента по именам.

    Raises:
        ValueError: Если в каталоге нет имени из bundle (ошибка сборки, не runtime).
    """
    names = BUNDLES[agent]
    missing = [name for name in names if name not in tools]
    if missing:
        raise ValueError(f'Bundle {agent!r}: отсутствуют инструменты {missing}')
    return tuple(tools[name] for name in names)
