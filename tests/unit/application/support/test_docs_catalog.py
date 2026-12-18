"""Навигация по пользовательской справке: сервис, адаптер каталога и защита путей."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.support.docs import (
    MAX_DOC_CHARS,
    TRUNCATED_NOTE,
    UserDocsService,
)
from src.infrastructure.logging import clear_log_context
from src.infrastructure.support import user_docs
from src.infrastructure.support.user_docs import FileDocsCatalog

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def docs_tree(tmp_path: Path) -> Path:
    """Минимальный каталог справки: вводная страница, порядок и вложенная папка."""
    docs = tmp_path / 'docs'
    (docs / 'guides').mkdir(parents=True)
    (docs / 'README.md').write_text('# Документация\n\nВводная.\n', encoding='utf-8')
    (docs / '01-start.md').write_text('# Первый вход\n\nТекст.\n', encoding='utf-8')
    (docs / '2-chat.md').write_text('# Чат\n\nТекст.\n', encoding='utf-8')
    (docs / '10-faq.md').write_text('# Вопросы\n\nТекст.\n', encoding='utf-8')
    (docs / 'guides' / 'deep-dive.md').write_text('# Подробнее\n\nТекст.\n', encoding='utf-8')
    return docs


def _service(root: Path) -> UserDocsService:
    """Сервис справки поверх файлового адаптера для тестового каталога."""
    return UserDocsService(FileDocsCatalog(root=root))


def test_documents_come_from_directory_and_keep_numeric_order(docs_tree: Path) -> None:
    """Список строится обходом папки: вводная первой, числа идут как порядок."""
    entries = _service(docs_tree).load_documents()

    assert [entry['path'] for entry in entries] == [
        'README.md',
        '01-start.md',
        '2-chat.md',
        '10-faq.md',
        'guides/deep-dive.md',
    ]


def test_document_label_uses_heading_then_filename(docs_tree: Path) -> None:
    """Подпись берётся из первого заголовка, а без него — из имени файла."""
    (docs_tree / '03-no-heading.md').write_text('Без заголовка.\n', encoding='utf-8')

    labels = {entry['path']: entry['label'] for entry in _service(docs_tree).load_documents()}

    assert labels['01-start.md'] == 'Первый вход'
    assert labels['03-no-heading.md'] == 'No heading'


def test_documents_expose_group_only_for_subfolders(docs_tree: Path) -> None:
    """Группа — имя подкаталога, для корневых страниц её нет."""
    groups = {entry['path']: entry['group'] for entry in _service(docs_tree).load_documents()}

    assert groups['README.md'] == ''
    assert groups['guides/deep-dive.md'] == 'guides'


def test_documents_skip_service_files_and_non_markdown(docs_tree: Path) -> None:
    """Черновики и не-markdown не попадают в навигацию."""
    (docs_tree / '_draft.md').write_text('# Черновик\n', encoding='utf-8')
    (docs_tree / 'notes.txt').write_text('текст', encoding='utf-8')

    paths = {entry['path'] for entry in _service(docs_tree).load_documents()}

    assert '_draft.md' not in paths
    assert 'notes.txt' not in paths


def test_documents_of_missing_directory_are_empty(tmp_path: Path) -> None:
    """Отсутствующий каталог даёт пустой список, а не исключение."""
    assert _service(tmp_path / 'missing').load_documents() == []


def test_read_document_returns_heading_and_text(docs_tree: Path) -> None:
    """Имя документа берётся из первого заголовка файла."""
    document = _service(docs_tree).read_document('01-start.md')

    assert document is not None
    title, body = document
    assert title == 'Первый вход'
    assert body == 'Текст.\n'


@pytest.mark.parametrize(
    'relative',
    ['../AGENTS.md', '/etc/passwd', 'guides/missing.md', 'guides', '', 'notes.txt'],
)
def test_read_document_rejects_unsafe_or_missing_paths(docs_tree: Path, relative: str) -> None:
    """Путь вне каталога, не-markdown и отсутствующий файл отклоняются."""
    assert _service(docs_tree).read_document(relative) is None


def test_traversal_attempt_is_logged_without_absolute_path(docs_tree: Path) -> None:
    """Отклонённый traversal виден в логе: только запрошенный путь, без корня ФС."""
    # Arrange: запрос страницы за пределами каталога справки.
    clear_log_context()
    buf, _ = _capture_json_logs()

    # Act: чтение документа по опасному относительному пути.
    document = _service(docs_tree).read_document('../secrets.md')

    # Assert: документа нет, отказ зафиксирован без абсолютного пути.
    assert document is None
    records = [
        item
        for item in _parse_json_lines(buf)
        if item['message'] == 'документация: путь за пределами каталога отклонён'
    ]
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert records[0]['requested'] == '../secrets.md'
    assert records[0]['code'] == 'docs_path_traversal'
    assert str(docs_tree) not in str(records[0])


def test_read_document_truncates_long_text(tmp_path: Path) -> None:
    """Очень длинный документ обрезается с явной пометкой."""
    docs = tmp_path / 'docs'
    docs.mkdir()
    (docs / 'long.md').write_text('# Длинный\n' + 'а' * (MAX_DOC_CHARS + 100), encoding='utf-8')

    document = _service(docs).read_document('long.md')

    assert document is not None
    _, body = document
    assert body.endswith(TRUNCATED_NOTE)
    assert len(body) < MAX_DOC_CHARS + len(TRUNCATED_NOTE) + 1


def test_repository_help_covers_every_user_page() -> None:
    """Справка репозитория читается целиком и не ссылается на удалённые файлы."""
    service = UserDocsService(FileDocsCatalog())
    entries = service.load_documents()

    assert entries
    for entry in entries:
        assert service.read_document(entry['path']) is not None, entry['path']


def test_second_load_does_not_read_files_until_tree_changes(
    monkeypatch: pytest.MonkeyPatch,
    docs_tree: Path,
) -> None:
    """Навигация кэшируется по подписи дерева и перечитывается после `mtime`."""
    # Arrange: считаем фактические чтения файлов (заголовок из начала файла).
    reads = 0
    original = user_docs._peek_heading

    def counting_peek(path: Path) -> str:
        nonlocal reads
        reads += 1
        return original(path)

    monkeypatch.setattr(user_docs, '_peek_heading', counting_peek)
    service = _service(docs_tree)

    # Act: первый вызов читает файлы, второй должен попасть в кэш.
    first = service.load_documents()
    reads_after_first = reads
    second = service.load_documents()

    # Assert: список не изменился, повторный вызов не трогал диск.
    assert first == second
    assert reads_after_first > 0
    assert reads == reads_after_first

    # Act: правка файла меняет `mtime`, то есть версию дерева.
    target = docs_tree / '01-start.md'
    changed = target.stat().st_mtime_ns + 10_000_000_000
    os.utime(target, ns=(changed, changed))

    # Assert: кэш инвалидирован и навигация читает файлы заново.
    assert service.load_documents() == first
    assert reads > reads_after_first


def test_read_document_is_cached_until_tree_changes(
    monkeypatch: pytest.MonkeyPatch,
    docs_tree: Path,
) -> None:
    """Содержимое страницы читается один раз на версию дерева."""
    # Arrange: считаем чтения markdown-файлов.
    reads = 0
    original = user_docs._read_markdown

    def counting_read(path: Path) -> tuple[str, str] | None:
        nonlocal reads
        reads += 1
        return original(path)

    monkeypatch.setattr(user_docs, '_read_markdown', counting_read)
    service = _service(docs_tree)

    # Act: два чтения одной страницы на неизменном дереве.
    first = service.read_document('01-start.md')
    second = service.read_document('01-start.md')

    # Assert: второй вызов взят из кэша.
    assert first == second == ('Первый вход', 'Текст.\n')
    assert reads == 1

    # Act: версия дерева изменилась.
    target = docs_tree / '01-start.md'
    changed = target.stat().st_mtime_ns + 10_000_000_000
    os.utime(target, ns=(changed, changed))
    service.read_document('01-start.md')

    # Assert: страница прочитана заново.
    assert reads == 2


def test_search_documents_ranks_title_and_returns_bounded_snippet(tmp_path: Path) -> None:
    """Поиск учитывает заголовок сильнее текста и не отдаёт документ целиком."""
    # Arrange: совпадение в заголовке и в теле против совпадения только в теле.
    docs = tmp_path / 'docs'
    docs.mkdir()
    (docs / 'errors.md').write_text(
        '# Ошибка запуска\n\nЕсли запуск завершился failed, проверьте worker.\n',
        encoding='utf-8',
    )
    (docs / 'other.md').write_text('# Другое\n\nfailed упоминается один раз.\n', encoding='utf-8')

    # Act.
    results = _service(docs).search_documents('запуск failed', limit=5)

    # Assert.
    assert [item['path'] for item in results] == ['errors.md', 'other.md']
    assert 'failed' in results[0]['snippet']
    assert len(results[0]['snippet']) <= 402


def test_search_documents_returns_empty_without_query_or_matches(docs_tree: Path) -> None:
    """Пустой запрос и отсутствие совпадений дают пустой список, а не весь каталог."""
    service = _service(docs_tree)
    assert service.search_documents('   ') == []
    assert service.search_documents('нет-такого-слова') == []
