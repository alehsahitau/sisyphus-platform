"""Продуктовая Markdown-память Sisyphus: библиотека и загрузчик.

Библиотека поставляется с релизом в `library/` и синкается в общий S3-префикс
`product/`. Для агентов это справочные данные только для чтения: файлы не дают
новых полномочий и не ослабляют HITL, безопасность и проверку владельца.
"""

from __future__ import annotations

from src.agent_core.memory.catalog import (
    PRODUCT_MEMORY_CORE,
    PRODUCT_MEMORY_CORE_MAX_CHARS,
    PRODUCT_MEMORY_FILE_MAX_CHARS,
    PRODUCT_MEMORY_FILES,
    PRODUCT_MEMORY_INDEX,
    PRODUCT_MEMORY_ROOT,
    PRODUCT_MEMORY_SOURCE,
    ProductMemoryError,
    load_product_memory_core,
    load_product_memory_files,
    product_memory_core_path,
    product_memory_object_key,
    validate_product_memory_files,
)

__all__ = [
    'PRODUCT_MEMORY_CORE',
    'PRODUCT_MEMORY_CORE_MAX_CHARS',
    'PRODUCT_MEMORY_FILES',
    'PRODUCT_MEMORY_FILE_MAX_CHARS',
    'PRODUCT_MEMORY_INDEX',
    'PRODUCT_MEMORY_ROOT',
    'PRODUCT_MEMORY_SOURCE',
    'ProductMemoryError',
    'load_product_memory_core',
    'load_product_memory_files',
    'product_memory_core_path',
    'product_memory_object_key',
    'validate_product_memory_files',
]
