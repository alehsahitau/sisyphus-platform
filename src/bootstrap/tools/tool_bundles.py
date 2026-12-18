"""Именованные bundles инструментов: один источник набора для агента.

Наборы задаются именами, а не индексами кортежа: добавление инструмента не
меняет порядок и не ломает регистрацию агента.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = ['BUNDLES', 'select_bundle']


BUNDLES: dict[str, tuple[str, ...]] = {
    'assistant': (
        'fetch_public_document',
        'search_public_web',
        'search_memory',
        'propose_memory',
        'propose_procedure',
    ),
    # Поддержка намеренно не получает память и веб-поиск.
    'support_assistant': (
        'search_product_docs',
        'get_run_diagnostics',
    ),
    # Системный агент исследования: только чтение, без записи и HITL.
    'research_assistant': (
        'search_memory',
        'fetch_public_document',
        'search_public_web',
    ),
}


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
