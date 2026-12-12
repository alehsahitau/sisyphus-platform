"""Навигация и полнотекстовый поиск по пользовательской справке продукта.

Раздел «Документация» не хранит список страниц: он строится обходом каталога,
поэтому новая страница появляется в UI от одного добавления файла. Заголовок
берётся из первого `#` файла, группа — из подкаталога, порядок — из числовых
префиксов имён.

Поиск для агента поддержки работает по тому же каталогу: заголовок, разделы и
сниппеты. Эмбеддингов нет: справка небольшая, а детерминированный поиск проще
проверить и дешевле на каждом ходе.
"""

from __future__ import annotations

import logging
import re
from functools import lru_cache
from pathlib import Path

_log = logging.getLogger(__name__)

__all__ = [
    'MAX_DOC_CHARS',
    'MAX_QUERY_CHARS',
    'MAX_SNIPPET_CHARS',
    'SEARCH_LIMIT_MAX',
    'TRUNCATED_NOTE',
    'docs_root',
    'load_documents',
    'read_document',
    'search_documents',
]

#: Предел текста, который отдаётся в состояние: длинный файл не должен
#: превращать дельту websocket в мегабайты.
MAX_DOC_CHARS = 60_000

#: Предел запроса и сниппета для инструмента поддержки.
MAX_QUERY_CHARS = 300
MAX_SNIPPET_CHARS = 400

#: Сколько результатов поиска можно запросить за один вызов.
SEARCH_LIMIT_MAX = 10

#: Пометка, которая добавляется к усечённому тексту. Справка — RU-поставка,
#: поэтому пометка не переводится вместе с интерфейсом.
TRUNCATED_NOTE = '\n\n---\n\n> Документ показан не целиком: превышен предел вывода.'

#: Сколько байт читается, чтобы узнать заголовок страницы.
_HEAD_BYTES = 4096

#: Поддерживаемые расширения: раздел читает только markdown.
_SUFFIXES = ('.md', '.markdown')

#: Заголовок первого уровня внутри документа — его видимое имя.
_DOC_TITLE = re.compile(r'^#\s+(.+?)\s*$')

#: Числовой префикс порядка в имени файла (`01-start.md`, `3_intro.md`).
_ORDER_PREFIX = re.compile(r'^\d+[\s._-]*')

#: Токен запроса: буквы, цифры, дефис и подчёркивание.
_TOKEN = re.compile(r'[\w-]+', re.UNICODE)

#: Сколько токенов запроса учитывать, чтобы поиск не раздувался.
_MAX_TOKENS = 8

#: Минимальная длина токена: односимвольные предлоги не несут смысла.
_MIN_TOKEN_LENGTH = 2


def docs_root() -> Path:
    """Каталог пользовательской справки рядом с `src/`."""
    return Path(__file__).resolve().parents[3] / 'docs' / 'user'


def load_documents(root: Path | None = None) -> list[dict[str, str]]:
    """Собрать страницы документации обходом каталога.

    Args:
        root: Каталог справки; по умолчанию каталог в репозитории.

    Returns:
        Список словарей `group`, `label`, `path`. Показаны все markdown-файлы
        каталога, кроме служебных (имя начинается с `.` или `_`). Порядок
        повторяет имена файлов с учётом числовых префиксов, а страница с именем
        `README` открывается первой как вводная.

    Кэш живёт на процесс: справка — данные поставки, навигация меняется только
    вместе с файлами. Ключ включает подпись дерева (`mtime`/размер), поэтому
    правка или добавление страницы инвалидирует запись без чтения содержимого
    остальных файлов.
    """
    docs = root or docs_root()
    entries = _cached_scan(str(docs), _tree_signature(docs))
    return [{'group': group, 'label': label, 'path': path} for group, label, path in entries]


def read_document(root: Path, relative: str) -> tuple[str, str] | None:
    """Прочитать markdown-документ по пути внутри каталога документации.

    Args:
        root: Каталог документации.
        relative: Путь из навигации, относительно каталога документации.

    Returns:
        Пары `(title, markdown)`; `None`, если путь выходит за каталог, не
        является markdown-файлом или файл не читается. Заголовок первого уровня
        убирается из текста: его показывает заголовок раздела.

    Проверка пути выполняется всегда, а содержимое читается один раз на версию
    дерева: повторное открытие той же страницы не трогает диск.
    """
    path = _safe_path(root, relative)
    if path is None:
        return None
    return _cached_read_document(str(path), _tree_signature(root))


def search_documents(query: str, limit: int = 5, root: Path | None = None) -> list[dict[str, str]]:
    """Найти страницы справки по запросу.

    Поиск детерминированный: токены запроса ищутся в заголовке и тексте,
    заголовок весит больше. Возвращается сниппет вокруг первого совпадения, а не
    весь документ: инструмент не должен отдавать модели мегабайты.

    Args:
        root: Каталог справки; по умолчанию каталог в репозитории.
        query: Запрос пользователя; пустой или слишком длинный обрезается/отклоняется.
        limit: Сколько результатов вернуть; ограничивается `SEARCH_LIMIT_MAX`.

    Returns:
        Список словарей `path`, `title`, `group`, `snippet` в порядке убывания
        релевантности. Пустой список — совпадений нет.
    """
    normalized = ' '.join(str(query or '').strip().casefold().split())[:MAX_QUERY_CHARS]
    if not normalized:
        return []
    tokens = tuple(dict.fromkeys(token for token in _TOKEN.findall(normalized) if len(token) >= _MIN_TOKEN_LENGTH))[
        :_MAX_TOKENS
    ]
    if not tokens:
        return []
    docs = root or docs_root()
    scored: list[tuple[int, dict[str, str], str, str]] = []
    for entry in load_documents(docs):
        document = read_document(docs, entry['path'])
        if document is None:
            continue
        title, body = document
        haystack = f'{title}\n{body}'.casefold()
        score = sum(min(haystack.count(token), 20) for token in tokens)
        if normalized in haystack:
            score += 10
        score += 3 * sum(1 for token in tokens if token in title.casefold())
        if score <= 0:
            continue
        scored.append((score, entry, title, body))
    scored.sort(key=lambda item: (-item[0], item[1]['path']))
    count = max(1, min(int(limit), SEARCH_LIMIT_MAX))
    return [
        {
            'path': entry['path'],
            'title': title,
            'group': entry['group'],
            'snippet': _snippet(body, tokens),
        }
        for _, entry, title, body in scored[:count]
    ]


def _snippet(body: str, tokens: tuple[str, ...]) -> str:
    """Вернуть фрагмент вокруг первого совпадения токена запроса."""
    folded = body.casefold()
    positions = [folded.find(token) for token in tokens if folded.find(token) >= 0]
    index = min(positions) if positions else 0
    half = MAX_SNIPPET_CHARS // 2
    start = max(0, index - half)
    end = min(len(body), start + MAX_SNIPPET_CHARS)
    fragment = ' '.join(body[start:end].split())
    prefix = '…' if start > 0 else ''
    suffix = '…' if end < len(body) else ''
    return f'{prefix}{fragment}{suffix}'


@lru_cache(maxsize=8)
def _cached_scan(
    root: str,
    _signature: tuple[tuple[str, int, int], ...],
) -> tuple[tuple[str, str, str], ...]:
    """Отсканировать каталог один раз на версию дерева (кэш по подписи)."""
    return tuple((entry['group'], entry['label'], entry['path']) for entry in _scan_documents(Path(root)))


def _scan_documents(docs: Path) -> list[dict[str, str]]:
    """Обойти каталог и собрать навигацию без учёта кэша."""
    entries: list[dict[str, str]] = []
    for path in docs.rglob('*'):
        relative = path.relative_to(docs).as_posix()
        if not _is_document(docs, path, relative):
            continue
        entries.append(
            {
                'group': '' if path.parent == docs else path.parent.name,
                'label': _document_label(path),
                'path': relative,
            }
        )
    return sorted(entries, key=_sort_key)


@lru_cache(maxsize=64)
def _cached_read_document(path: str, _signature: tuple[tuple[str, int, int], ...]) -> tuple[str, str] | None:
    """Прочитать файл по уже проверенному пути (кэш по подписи дерева)."""
    return _read_markdown(Path(path))


def _read_markdown(path: Path) -> tuple[str, str] | None:
    """Прочитать markdown, снять заголовок и ограничить длину."""
    try:
        text = path.read_text(encoding='utf-8', errors='replace')
    except OSError:
        return None
    title = _first_heading(text) or path.stem
    if title:
        text = _without_first_heading(text)
    if len(text) > MAX_DOC_CHARS:
        text = text[:MAX_DOC_CHARS] + TRUNCATED_NOTE
    return title, text


def _tree_signature(docs: Path) -> tuple[tuple[str, int, int], ...]:
    """Подпись дерева: относительный путь, `mtime_ns` и размер каждого узла.

    `stat` не читает содержимое, поэтому проверка дешевле повторного чтения
    markdown-файлов и при этом ловит правку, добавление и удаление страницы.
    """
    signature: list[tuple[str, int, int]] = []
    for path in docs.rglob('*'):
        try:
            stat = path.stat()
        except OSError:
            continue
        signature.append((path.relative_to(docs).as_posix(), stat.st_mtime_ns, stat.st_size))
    signature.sort()
    return tuple(signature)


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
    except OSError:
        return ''


def _first_heading(text: str) -> str:
    """Взять первый заголовок первого уровня как имя документа."""
    for line in text.splitlines():
        title = _DOC_TITLE.match(line)
        if title:
            return title.group(1)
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
