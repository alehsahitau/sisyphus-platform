"""Файловый адаптер пользовательской справки `docs/user`.

Весь доступ к диску — обход, `stat`, чтение markdown и проверка пути — живёт
здесь: application получает готовое содержимое через `DocsCatalogPort` и не
знает структуру каталога. Путь чтения недоверенный, поэтому проверка выхода за
корень выполняется на каждом обращении.
"""

from __future__ import annotations

import re
from pathlib import Path

from src.application.support.docs import MAX_DOC_CHARS, TRUNCATED_NOTE
from src.infrastructure.logging import get_logger

__all__ = ['FileDocsCatalog', 'default_docs_root']

_log = get_logger(__name__)

#: Сколько байт читается, чтобы узнать заголовок страницы.
_HEAD_BYTES = 4096

#: Поддерживаемые расширения: раздел читает только markdown.
_SUFFIXES = ('.md', '.markdown')

#: Заголовок первого уровня внутри документа — его видимое имя.
_DOC_TITLE = re.compile(r'^#\s+(.+?)\s*$')

#: Числовой префикс порядка в имени файла (`01-start.md`, `3_intro.md`).
_ORDER_PREFIX = re.compile(r'^\d+[\s._-]*')


def default_docs_root() -> Path:
    """Каталог пользовательской справки рядом с `src/`."""
    return Path(__file__).resolve().parents[3] / 'docs' / 'user'


class FileDocsCatalog:
    """Каталог справки на диске, реализующий `DocsCatalogPort`."""

    def __init__(self, root: Path | None = None) -> None:
        """Запомнить корень справки; по умолчанию — каталог поставки."""
        self._root = Path(root) if root is not None else default_docs_root()

    def tree_signature(self) -> tuple[tuple[str, int, int], ...]:
        """Подпись дерева: относительный путь, `mtime_ns` и размер каждого узла.

        `stat` не читает содержимое, поэтому проверка дешевле повторного чтения
        markdown-файлов и при этом ловит правку, добавление и удаление страницы.
        """
        signature: list[tuple[str, int, int]] = []
        for path in self._root.rglob('*'):
            try:
                stat = path.stat()
            except OSError as exc:
                _log.debug(
                    'документация: узел пропущен при подписи дерева',
                    extra={'error_type': type(exc).__name__},
                )
                continue
            signature.append((path.relative_to(self._root).as_posix(), stat.st_mtime_ns, stat.st_size))
        signature.sort()
        return tuple(signature)

    def scan_documents(self) -> list[dict[str, str]]:
        """Обойти каталог и собрать навигацию в порядке показа."""
        entries: list[dict[str, str]] = []
        for path in self._root.rglob('*'):
            relative = path.relative_to(self._root).as_posix()
            if not _is_document(self._root, path, relative):
                continue
            entries.append(
                {
                    'group': '' if path.parent == self._root else path.parent.name,
                    'label': _document_label(path),
                    'path': relative,
                }
            )
        return sorted(entries, key=_sort_key)

    def read_document(self, relative: str) -> tuple[str, str] | None:
        """Прочитать markdown по уже проверенному пути и ограничить длину."""
        path = _safe_path(self._root, relative)
        if path is None:
            return None
        return _read_markdown(path)


def _read_markdown(path: Path) -> tuple[str, str] | None:
    """Прочитать markdown, снять заголовок и ограничить длину."""
    try:
        text = path.read_text(encoding='utf-8', errors='replace')
    except OSError as exc:
        _log.debug('документация: файл не прочитан', extra={'error_type': type(exc).__name__})
        return None
    title = _first_heading(text) or path.stem
    if title:
        text = _without_first_heading(text)
    if len(text) > MAX_DOC_CHARS:
        text = text[:MAX_DOC_CHARS] + TRUNCATED_NOTE
    return title, text


def _is_document(docs: Path, path: Path, relative: str) -> bool:
    """Отобрать обычный markdown-файл, доступный через навигацию."""
    if path.name.startswith(('.', '_')):
        return False
    return path.is_file() and _safe_path(docs, relative) is not None


def _document_label(path: Path) -> str:
    """Имя страницы: заголовок из начала файла, иначе — имя файла без префикса."""
    title = _peek_heading(path)
    if title:
        return title
    stem = _ORDER_PREFIX.sub('', path.stem).replace('-', ' ').replace('_', ' ').strip()
    return stem[:1].upper() + stem[1:] if stem else path.stem


def _peek_heading(path: Path) -> str:
    """Прочитать начало файла и вернуть первый заголовок первого уровня."""
    try:
        with path.open('r', encoding='utf-8', errors='replace') as handle:
            return _first_heading(handle.read(_HEAD_BYTES))
    except OSError as exc:
        _log.debug('документация: заголовок страницы не прочитан', extra={'error_type': type(exc).__name__})
        return ''


def _first_heading(text: str) -> str:
    """Взять первый заголовок первого уровня как имя документа."""
    for line in text.splitlines():
        title = _DOC_TITLE.match(line)
        if title:
            heading = title.group(1)
            if isinstance(heading, str):
                return str(heading)
    return ''


def _without_first_heading(text: str) -> str:
    """Убрать заголовок первого уровня: раздел рисует его отдельно."""
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if _DOC_TITLE.match(line):
            del lines[index]
            break
    return ''.join(lines).lstrip('\n')


def _sort_key(entry: dict[str, str]) -> tuple[object, ...]:
    """Вводная страница первой, затем порядок имён с учётом числовых префиксов."""
    parts = tuple(Path(entry['path']).parts)
    is_readme = Path(entry['path']).stem.lower() == 'readme'
    return (not is_readme, len(parts), tuple(_natural_key(part) for part in parts))


def _natural_key(text: str) -> tuple[object, ...]:
    """Разбить имя на числа и строки, чтобы `2-…` шёл раньше `10-…`."""
    return tuple(int(chunk) if chunk.isdigit() else chunk for chunk in re.split(r'(\d+)', text))


def _safe_path(root: Path, relative: str) -> Path | None:
    """Разрешить путь только внутри каталога документации и только markdown."""
    if not relative:
        return None
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError:
        # Попытка выйти за каталог справки: в лог идёт только сам запрошенный
        # относительный путь, без абсолютного пути файловой системы.
        _log.warning(
            'документация: путь за пределами каталога отклонён',
            extra={'requested': relative[:128], 'code': 'docs_path_traversal'},
        )
        return None
    if candidate.suffix.lower() not in _SUFFIXES or not candidate.is_file():
        return None
    return candidate
