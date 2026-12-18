"""Sandbox-инструменты doc_analyst: envelope, path guard и runner извлечения/поиска."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
import zipfile
from types import SimpleNamespace
from typing import Any

from src.bootstrap.tools.doc_tools import _DOC_RUNNER_SCRIPT, build_doc_analyst_tools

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


def _run_runner(tmp_path: Any, op: str, args: dict[str, Any]) -> dict[str, Any]:
    payload = {'op': op, 'args': args, 'workspace': str(tmp_path / 'workspace')}
    encoded = base64.b64encode(json.dumps(payload).encode('utf-8')).decode('ascii')
    completed = subprocess.run(  # noqa: S603 - фиксированный runner-скрипт в тесте
        [sys.executable, '-c', _DOC_RUNNER_SCRIPT, encoded],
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
