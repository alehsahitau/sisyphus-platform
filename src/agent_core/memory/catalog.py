"""Каталог и валидатор продуктовой Markdown-памяти Sisyphus.

Библиотека — обычные Markdown-файлы без frontmatter: ядро `PRODUCT.md` всегда
идёт в контекст, остальные файлы перечислены в его индексе и читаются по
требованию. Загрузка идёт через `importlib.resources`, поэтому пакет работает
и из исходного дерева, и из установленного дистрибутива. Состав и бюджеты
проверяются fail-closed до синка и до попадания текста в runtime.
"""

from __future__ import annotations

from importlib.resources import files
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping
    from importlib.resources.abc import Traversable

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

#: Общий S3-префикс продуктовой памяти; lifecycle бакета его не удаляет.
PRODUCT_MEMORY_ROOT = 'product/'
#: Каталог библиотеки внутри пакета `src.agent_core.memory`.
PRODUCT_MEMORY_SOURCE = 'library'
#: Ядро, которое всегда попадает в системный контекст агента.
PRODUCT_MEMORY_CORE = 'PRODUCT.md'
#: Дополнительные файлы библиотеки; каждый обязан упоминаться в индексе ядра.
PRODUCT_MEMORY_INDEX = ('MEMORY_AND_EVIDENCE.md',)
#: Полный ожидаемый состав библиотеки: ядро и файлы по требованию.
PRODUCT_MEMORY_FILES = (PRODUCT_MEMORY_CORE, *PRODUCT_MEMORY_INDEX)
PRODUCT_MEMORY_CORE_MAX_CHARS = 1200
PRODUCT_MEMORY_FILE_MAX_CHARS = 8000

_CORE_INDEX_HEADING = '## Индекс'
_MARKDOWN_SUFFIX = '.md'


class ProductMemoryError(ValueError):
    """Нарушен контракт продуктовой памяти: состав, бюджет или индекс."""


def product_memory_core_path() -> str:
    """Вернуть относительный POSIX-путь ядра продуктовой памяти."""
    return PRODUCT_MEMORY_CORE


def product_memory_object_key(relative_path: str) -> str:
    """Вернуть S3-ключ `product/<relative>` для файла библиотеки.

    Raises:
        ValueError: Путь пустой, абсолютный, с обратным слэшем, сегментами
            `..`/`.` или не является Markdown-файлом.
    """
    if not relative_path or relative_path.startswith('/') or '\\' in relative_path:
        raise ValueError('относительный путь продуктовой памяти недопустим')
    parts = relative_path.split('/')
    if any(part in {'', '.', '..'} for part in parts) or not relative_path.endswith(_MARKDOWN_SUFFIX):
        raise ValueError('относительный путь продуктовой памяти недопустим')
    return f'{PRODUCT_MEMORY_ROOT}{relative_path}'


def _library_root(root: Traversable | None) -> Traversable:
    """Вернуть корень библиотеки из пакета или тестовый `Traversable`."""
    if root is not None:
        return root
    return files(__package__).joinpath(PRODUCT_MEMORY_SOURCE)


def _read_tree(root: Traversable, prefix: str = '') -> dict[str, str]:
    """Рекурсивно прочитать Markdown-файлы дерева и нормализовать переводы строк."""
    if not root.is_dir():
        raise ProductMemoryError(f'библиотека продуктовой памяти не найдена: {prefix or PRODUCT_MEMORY_SOURCE}')
    collected: dict[str, str] = {}
    for entry in sorted(root.iterdir(), key=lambda item: item.name):
        relpath = f'{prefix}{entry.name}'
        if entry.is_dir():
            collected.update(_read_tree(entry, f'{relpath}/'))
            continue
        if not entry.is_file() or not entry.name.endswith(_MARKDOWN_SUFFIX):
            raise ProductMemoryError(f'в продуктовой памяти только Markdown-файлы: {relpath}')
        try:
            text = entry.read_text(encoding='utf-8')
        except (OSError, UnicodeDecodeError) as exc:
            raise ProductMemoryError(f'файл продуктовой памяти не читается как UTF-8: {relpath}') from exc
        collected[relpath] = text.replace('\r\n', '\n').replace('\r', '\n')
    return collected


def validate_product_memory_files(files_map: Mapping[str, str]) -> None:
    """Проверить состав библиотеки, бюджеты и индекс дополнительных файлов.

    Raises:
        ProductMemoryError: Состав не совпадает с каталогом, файл пуст,
            содержит CR, превышает бюджет или в ядре нет индекса файлов.
    """
    expected = set(PRODUCT_MEMORY_FILES)
    actual = set(files_map)
    missing = sorted(expected - actual)
    unexpected = sorted(actual - expected)
    if missing or unexpected:
        raise ProductMemoryError(
            f'состав продуктовой памяти не совпадает: missing={missing}, unexpected={unexpected}',
        )
    for name in PRODUCT_MEMORY_FILES:
        text = files_map[name]
        if not text.strip():
            raise ProductMemoryError(f'файл продуктовой памяти пуст: {name}')
        limit = PRODUCT_MEMORY_CORE_MAX_CHARS if name == PRODUCT_MEMORY_CORE else PRODUCT_MEMORY_FILE_MAX_CHARS
        if len(text) > limit:
            raise ProductMemoryError(f'файл продуктовой памяти {name} превышает бюджет {limit} символов')
        if '\r' in text:
            raise ProductMemoryError(f'файл продуктовой памяти {name} содержит CR')
    core = files_map[PRODUCT_MEMORY_CORE]
    index_at = core.rfind(_CORE_INDEX_HEADING)
    if index_at < 0:
        raise ProductMemoryError(f'{PRODUCT_MEMORY_CORE} без секции "{_CORE_INDEX_HEADING}"')
    index_block = core[index_at:]
    missing_index = [name for name in PRODUCT_MEMORY_INDEX if name not in index_block]
    if missing_index:
        raise ProductMemoryError(f'индекс {PRODUCT_MEMORY_CORE} не перечисляет файлы: {missing_index}')


def load_product_memory_files(*, root: Traversable | None = None) -> dict[str, str]:
    """Прочитать и проверить библиотеку продуктовой памяти из ресурсов пакета.

    Args:
        root: Корень библиотеки для тестов; по умолчанию `library/` пакета.

    Raises:
        ProductMemoryError: Библиотека отсутствует или нарушен её контракт.
    """
    collected = _read_tree(_library_root(root))
    validate_product_memory_files(collected)
    return dict(sorted(collected.items()))


def load_product_memory_core(*, root: Traversable | None = None) -> str:
    """Вернуть текст ядра `PRODUCT.md` после проверки всей библиотеки."""
    return load_product_memory_files(root=root)[PRODUCT_MEMORY_CORE]
