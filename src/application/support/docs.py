"""Навигация и полнотекстовый поиск по пользовательской справке продукта.

Раздел «Документация» не хранит список страниц: его строит адаптер каталога,
поэтому новая страница появляется в UI от одного добавления файла. Заголовок
берётся из первого `#`, группа — из подкаталога, порядок — из числовых
префиксов имён. Файловый I/O живёт в адаптере за `DocsCatalogPort`.

Поиск для агента поддержки работает по тому же каталогу: заголовок, разделы и
сниппеты. Эмбеддингов нет: справка небольшая, а детерминированный поиск проще
проверить и дешевле на каждом ходе.
"""

from __future__ import annotations

import re
import threading
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.application.support.ports import DocsCatalogPort

__all__ = [
    'MAX_DOC_CHARS',
    'MAX_QUERY_CHARS',
    'MAX_SNIPPET_CHARS',
    'SEARCH_LIMIT_MAX',
    'TRUNCATED_NOTE',
    'UserDocsService',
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

#: Токен запроса: буквы, цифры, дефис и подчёркивание.
_TOKEN = re.compile(r'[\w-]+', re.UNICODE)

#: Сколько токенов запроса учитывать, чтобы поиск не раздувался.
_MAX_TOKENS = 8

#: Минимальная длина токена: односимвольные предлоги не несут смысла.
_MIN_TOKEN_LENGTH = 2

#: Сколько прочитанных страниц помнить до инвалидации дерева.
_READ_CACHE_LIMIT = 64


class UserDocsService:
    """Прикладной доступ к справке с кэшем по подписи дерева.

    Кэш живёт на процесс: справка — данные поставки, навигация меняется только
    вместе с файлами. Подпись дерева (`mtime`/размер) приходит от адаптера,
    поэтому правка или добавление страницы инвалидирует запись без повторного
    чтения остальных файлов.
    """

    def __init__(self, catalog: DocsCatalogPort) -> None:
        """Сохранить адаптер чтения каталога."""
        self._catalog = catalog
        self._lock = threading.Lock()
        self._scan_cache: tuple[tuple[tuple[str, int, int], ...], tuple[tuple[str, str, str], ...]] | None = None
        self._read_cache: dict[tuple[str, tuple[tuple[str, int, int], ...]], tuple[str, str]] = {}

    def load_documents(self) -> list[dict[str, str]]:
        """Собрать страницы документации через адаптер каталога.

        Returns:
            Список словарей `group`, `label`, `path`. Показаны все markdown-файлы
            каталога, кроме служебных (имя начинается с `.` или `_`). Порядок
            повторяет имена файлов с учётом числовых префиксов, а страница с именем
            `README` открывается первой как вводная.
        """
        entries = self._cached_scan(self._catalog.tree_signature())
        return [{'group': group, 'label': label, 'path': path} for group, label, path in entries]

    def _cached_scan(
        self,
        signature: tuple[tuple[str, int, int], ...],
    ) -> tuple[tuple[str, str, str], ...]:
        """Обойти каталог один раз на версию дерева."""
        with self._lock:
            cached = self._scan_cache
            if cached is not None and cached[0] == signature:
                return cached[1]
        entries = tuple(
            (str(entry['group']), str(entry['label']), str(entry['path'])) for entry in self._catalog.scan_documents()
        )
        with self._lock:
            self._scan_cache = (signature, entries)
            self._read_cache.clear()
        return entries

    def read_document(self, relative: str) -> tuple[str, str] | None:
        """Прочитать markdown-документ по пути внутри каталога документации.

        Args:
            relative: Путь из навигации, относительно каталога документации.

        Returns:
            Пара `(title, markdown)`; `None`, если путь выходит за каталог, не
            является markdown-файлом или файл не читается. Заголовок первого
            уровня убирает адаптер: его показывает заголовок раздела.

        Проверка пути выполняется адаптером на каждом вызове, а успешное
        содержимое кэшируется на версию дерева: повторное открытие той же
        страницы не трогает диск. Отказ не кэшируется, чтобы попытка выйти за
        каталог каждый раз попадала в лог.
        """
        signature = self._catalog.tree_signature()
        key = (relative, signature)
        with self._lock:
            cached = self._read_cache.get(key)
        if cached is not None:
            return cached
        document = self._catalog.read_document(relative)
        if document is None:
            return None
        with self._lock:
            if len(self._read_cache) >= _READ_CACHE_LIMIT:
                self._read_cache.pop(next(iter(self._read_cache)))
            self._read_cache[key] = document
        return document

    def search_documents(self, query: str, limit: int = 5) -> list[dict[str, str]]:
        """Найти страницы справки по запросу.

        Поиск детерминированный: токены запроса ищутся в заголовке и тексте,
        заголовок весит больше. Возвращается сниппет вокруг первого совпадения, а не
        весь документ: инструмент не должен отдавать модели мегабайты.

        Args:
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
        scored: list[tuple[int, dict[str, str], str, str]] = []
        for entry in self.load_documents():
            document = self.read_document(entry['path'])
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
