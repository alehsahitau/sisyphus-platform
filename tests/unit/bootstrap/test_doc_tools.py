"""Sandbox-инструменты doc_analyst: envelope, path guard и runner извлечения/поиска."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
import zipfile
from types import SimpleNamespace
from typing import Any

import pytest

from src.bootstrap.tools.doc_tools import (
    _DOC_RUNNER_SCRIPT,
    _MAX_INFLATED_BYTES,
    _MAX_PDF_CHARS,
    _MAX_PDF_PAGES,
    _MAX_PDF_STREAMS,
    _build_doc_runner_script,
    build_doc_analyst_tools,
)

_MARKER = '__SISYPHUS_DOC_RESULT__'


class _FakeDocBackend:
    """Фейковый sandbox backend с markdown-ответом doc-runner-а."""

    def __init__(self, payload: dict[str, Any] | None = None, *, exit_code: int = 0) -> None:
        self.payload = payload or {
            'ok': True,
            'data': {'path': '/workspace/report.pdf', 'format': 'pdf', 'text': 'Hello', 'truncated': False},
            'error_code': '',
            'message': '',
        }
        self.exit_code = exit_code
        self.calls: list[tuple[str, int | None]] = []

    def execute(self, command: str, *, timeout: int | None = None) -> SimpleNamespace:
        self.calls.append((command, timeout))
        if self.exit_code != 0:
            return SimpleNamespace(output='VFS fallback: execute disabled', exit_code=self.exit_code)
        return SimpleNamespace(
            output='noise\n' + _MARKER + json.dumps(self.payload),
            exit_code=0,
        )


def _tools(backend: _FakeDocBackend) -> dict[str, Any]:
    return {
        tool.name: tool
        for tool in build_doc_analyst_tools(
            backend=backend,
            workspace_dir='/workspace',
            timeout_sec=19,
        )
    }


async def test_doc_tools_are_typed_and_mark_untrusted_data() -> None:
    """doc-tools шлют base64-запрос в sandbox, таймаут и provenance untrusted_data."""
    backend = _FakeDocBackend()
    tools = _tools(backend)

    assert list(tools) == ['extract_document_text', 'search_document']
    result = await tools['extract_document_text'].ainvoke({'path': 'report.pdf', 'page_end': 2})

    assert result['status'] == 'ok'
    assert result['provenance']['trust_level'] == 'untrusted_data'
    assert result['data']['text'] == 'Hello'
    assert backend.calls[0][1] == 19
    command = backend.calls[0][0]
    assert command.startswith('cd /workspace && ')
    assert 'python3 -c' in command
    assert 'report.pdf' not in command


async def test_doc_tools_reject_path_traversal_before_sandbox() -> None:
    """Путь вне workspace отклоняется на хосте и не запускает runner."""
    backend = _FakeDocBackend()
    tools = _tools(backend)

    result = await tools['search_document'].ainvoke({'path': '../secret.pdf', 'query': 'x'})

    assert result['status'] == 'error'
    assert result['error_code'] == 'invalid_argument'
    assert backend.calls == []


async def test_doc_tools_map_vfs_fallback_to_unavailable() -> None:
    """При VFS fallback инструмент честно сообщает unavailable."""
    backend = _FakeDocBackend(exit_code=1)
    tools = _tools(backend)

    result = await tools['extract_document_text'].ainvoke({'path': '/workspace/data.pdf'})

    assert result['status'] == 'error'
    assert result['error_code'] == 'unavailable'


async def test_doc_tools_mask_runner_error_message_before_envelope() -> None:
    """Сообщение ошибки runner-а маскируется на хосте: email и ключ не уходят модели."""
    backend = _FakeDocBackend(
        {
            'ok': False,
            'data': {},
            'error_code': 'internal',
            'message': 'RuntimeError: failed ivan@example.com sk-1234567890abcdef1234567890abcdef',
        }
    )
    tools = _tools(backend)

    result = await tools['extract_document_text'].ainvoke({'path': '/workspace/data.pdf'})

    assert result['status'] == 'error'
    assert 'ivan@example.com' not in str(result)
    assert 'sk-1234567890abcdef' not in str(result)
    assert '<EMAIL>' in result['message']
    assert '<API_KEY>' in result['message']


def _run_runner(
    tmp_path: Any,
    op: str,
    args: dict[str, Any],
    *,
    script: str = _DOC_RUNNER_SCRIPT,
) -> dict[str, Any]:
    payload = {'op': op, 'args': args, 'workspace': str(tmp_path / 'workspace')}
    encoded = base64.b64encode(json.dumps(payload).encode('utf-8')).decode('ascii')
    completed = subprocess.run(  # noqa: S603 - фиксированный runner-скрипт в тесте
        [sys.executable, '-c', script, encoded],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    marker_at = completed.stdout.rfind(_MARKER)
    assert marker_at >= 0, completed.stdout + completed.stderr
    decoded: dict[str, Any] = json.loads(completed.stdout[marker_at + len(_MARKER) :].splitlines()[0])
    return decoded


def test_doc_runner_extracts_text_and_searches_with_line_locators(tmp_path: Any) -> None:
    """Embedded runner извлекает MD и ищет строку без учёта регистра с locator."""
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'notes.md').write_text('Alpha line\nBeta Deadline: June 1\nGamma\n', encoding='utf-8')

    extracted = _run_runner(tmp_path, 'extract', {'path': 'notes.md', 'max_chars': 1000})
    searched = _run_runner(tmp_path, 'search', {'path': 'notes.md', 'query': 'deadline'})

    assert extracted['ok'] is True
    assert 'Beta Deadline' in extracted['data']['text']
    assert extracted['data']['format'] == 'md'
    assert extracted['data']['line_count'] == 3
    assert searched['ok'] is True
    assert searched['data']['hit_count'] == 1
    assert searched['data']['hits'][0]['locator'] == 'line 2'
    assert 'Deadline' in searched['data']['hits'][0]['context']


def test_doc_runner_extracts_docx_html_and_rejects_escape(tmp_path: Any) -> None:
    """Runner читает DOCX/HTML, не тащит script/style и блокирует выход из workspace."""
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    document_xml = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body><w:p><w:r><w:t>DOCX Hello</w:t></w:r></w:p></w:body></w:document>'
    )
    with zipfile.ZipFile(workspace / 'sample.docx', 'w') as archive:
        archive.writestr('word/document.xml', document_xml)
    (workspace / 'page.html').write_text(
        '<html><head><script>evil()</script><style>p{}</style></head><body><p>Visible text</p></body></html>',
        encoding='utf-8',
    )

    docx = _run_runner(tmp_path, 'extract', {'path': 'sample.docx'})
    html = _run_runner(tmp_path, 'extract', {'path': 'page.html'})
    escaped = _run_runner(tmp_path, 'extract', {'path': '../outside.txt'})

    assert docx['ok'] is True
    assert 'DOCX Hello' in docx['data']['text']
    assert html['ok'] is True
    assert 'Visible text' in html['data']['text']
    assert 'evil()' not in html['data']['text']
    assert escaped['ok'] is False
    assert escaped['error_code'] == 'invalid_argument'


def test_doc_runner_not_found_message_does_not_echo_user_path(tmp_path: Any) -> None:
    """Runner не возвращает сырой путь с PII/секретом в тексте ошибки."""
    workspace = tmp_path / 'workspace'
    workspace.mkdir()

    result = _run_runner(tmp_path, 'extract', {'path': 'ivan@example.com-sk-1234567890abcdef.pdf'})

    assert result['ok'] is False
    assert result['error_code'] == 'not_found'
    assert 'ivan@example.com' not in str(result)
    assert 'sk-1234567890abcdef' not in str(result)


def _small_limit_script() -> str:
    """Скрипт с уменьшенными пределами: тест проверяет логику без 20-МБ бомб."""
    return _build_doc_runner_script(
        max_inflated_bytes=1024,
        max_pdf_streams=2,
        max_pdf_pages=2,
        max_pdf_chars=1000,
    )


def test_doc_runner_rejects_docx_zip_bomb_before_unbounded_read(tmp_path: Any) -> None:
    """DOCX с распакованным `word/document.xml` больше лимита отклоняется."""
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    with zipfile.ZipFile(workspace / 'bomb.docx', 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('word/document.xml', '<w:document>' + ('A' * 4096) + '</w:document>')

    result = _run_runner(tmp_path, 'extract', {'path': 'bomb.docx'}, script=_small_limit_script())

    assert result['ok'] is False
    assert result['error_code'] == 'invalid_argument'
    assert 'лимит' in result['message'] or 'распак' in result['message']


def test_doc_runner_rejects_pptx_zip_bomb_total_budget(tmp_path: Any) -> None:
    """PPTX тратит общий распакованный бюджет на все выбранные слайды."""
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    with zipfile.ZipFile(workspace / 'bomb.pptx', 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for index in (1, 2):
            archive.writestr(
                f'ppt/slides/slide{index}.xml',
                f'<p:sld xmlns:p="urn:p" xmlns:a="urn:a"><a:t>{"B" * 700}</a:t></p:sld>',
            )

    result = _run_runner(tmp_path, 'extract', {'path': 'bomb.pptx'}, script=_small_limit_script())

    assert result['ok'] is False
    assert result['error_code'] == 'invalid_argument'
    assert 'лимит' in result['message'] or 'распак' in result['message']


def test_doc_runner_rejects_pdf_stream_bomb_before_pypdf(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """PDF с числом потоков выше предела не доходит до pypdf."""
    import sys  # noqa: PLC0415 - подмена модуля для проверки ленивости
    import types  # noqa: PLC0415 - подмена модуля для проверки ленивости

    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    content = b'%PDF-1.4\n' + b''.join(b'stream\n(text)\nendstream\n' for _ in range(4))
    (workspace / 'bomb.pdf').write_bytes(content)

    class _Reader:
        def __init__(self, _path: str) -> None:
            raise AssertionError('PdfReader не должен вызываться до проверки потоков')

    fake = types.ModuleType('pypdf')
    fake.PdfReader = _Reader  # ty: ignore[missing-attribute]
    monkeypatch.setitem(sys.modules, 'pypdf', fake)
    namespace: dict[str, Any] = {'__name__': 'doc_runner_test'}
    exec(compile(_small_limit_script(), '<doc-runner>', 'exec'), namespace)  # noqa: S102 - фиксированный скрипт проекта

    with pytest.raises(namespace['ToolError']) as exc_info:
        namespace['_pdf_blocks'](workspace / 'bomb.pdf', 1, 2)

    assert exc_info.value.code == 'invalid_argument'
    assert 'потоков' in exc_info.value.message


def test_doc_runner_pdf_extracts_only_selected_pages_lazily(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """`extract_text` вызывается только у выбранных страниц, а не у всего PDF."""
    import sys  # noqa: PLC0415 - подмена модуля для проверки ленивости
    import types  # noqa: PLC0415 - подмена модуля для проверки ленивости

    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'book.pdf').write_bytes(b'%PDF-1.4\n')

    class _Page:
        def __init__(self, number: int) -> None:
            self.number = number
            self.extracted = False

        def extract_text(self) -> str:
            self.extracted = True
            return f'page-{self.number}'

    pages = [_Page(number) for number in range(1, 6)]

    class _Reader:
        def __init__(self, _path: str) -> None:
            self.pages = pages

    fake = types.ModuleType('pypdf')
    fake.PdfReader = _Reader  # ty: ignore[missing-attribute]
    monkeypatch.setitem(sys.modules, 'pypdf', fake)
    namespace: dict[str, Any] = {'__name__': 'doc_runner_test'}
    exec(compile(_small_limit_script(), '<doc-runner>', 'exec'), namespace)  # noqa: S102 - фиксированный скрипт проекта

    blocks, meta = namespace['_pdf_blocks'](workspace / 'book.pdf', 2, 2)

    assert [locator for locator, _ in blocks] == ['page 2']
    assert [page.extracted for page in pages] == [False, True, False, False, False]
    assert meta['page_count'] == 5


def test_doc_runner_embeds_extraction_limits() -> None:
    """Автономный скрипт вшивает пределы doc_tools, а не локальные числа."""
    assert f'MAX_INFLATED_BYTES = {_MAX_INFLATED_BYTES}' in _DOC_RUNNER_SCRIPT
    assert f'MAX_PDF_STREAMS = {_MAX_PDF_STREAMS}' in _DOC_RUNNER_SCRIPT
    assert f'MAX_PDF_PAGES = {_MAX_PDF_PAGES}' in _DOC_RUNNER_SCRIPT
    assert f'MAX_PDF_CHARS = {_MAX_PDF_CHARS}' in _DOC_RUNNER_SCRIPT


def test_doc_runner_internal_error_omits_exception_text(tmp_path: Any) -> None:
    """Неожиданное исключение runner-а не уносит сырой текст с секретом в envelope."""
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    (workspace / 'notes.md').write_text('text', encoding='utf-8')

    result = _run_runner(tmp_path, 'extract', {'path': 'notes.md', 'max_chars': 'sk-1234567890abcdef'})

    assert result['ok'] is False
    assert result['error_code'] == 'internal'
    assert 'sk-1234567890abcdef' not in str(result)
    assert 'invalid literal' not in str(result)
    assert result['message'].startswith('ValueError:')
