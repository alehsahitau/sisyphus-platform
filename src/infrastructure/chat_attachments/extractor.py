"""Детерминированное извлечение текста из документов чата (`.txt`/`.md`/`.docx`/`.pdf`).

Реализует `ChatTextExtractorPort` без обращений к LLM и без записи данных:
- `.txt`/`.md`: декодирование UTF-8/CP1251;
- `.csv`: ограниченный табличный текст без управления формулами;
- `.docx`: абзацы XML `word/document.xml` из ZIP-контейнера;
- `.pdf`: необязательный `pypdf`, иначе безопасный разбор текстовых потоков
  с лимитами распаковки, числа потоков и объёма извлечённого текста.
"""

from __future__ import annotations

import importlib
import io
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import PurePosixPath

from src.application.chat_attachments import ChatAttachmentError, ChatTextExtractorPort, extract_csv_text
from src.infrastructure.logging import get_logger

_log = get_logger(__name__)

__all__ = ['DeterministicChatTextExtractor']

#: Предел распакованного объёма для `.docx`/PDF-потоков (защита от zip/deflate-bomb).
MAX_INFLATED_BYTES = 20 * 1024 * 1024
#: Максимум потоков PDF, разбираемых fallback-парсером.
MAX_PDF_STREAMS = 256
#: Максимум страниц и символов, извлекаемых из одного PDF.
MAX_PDF_PAGES = 20
MAX_PDF_CHARS = 200_000
#: Общий предел извлечённых из PDF литералов.
MAX_PDF_LITERAL_CHARS = MAX_PDF_CHARS

_PDF_BACKSLASH = 0x5C
_PDF_CR = 0x0D
_PDF_LF = 0x0A
_PDF_OCTAL_START = 0x30
_PDF_OCTAL_END = 0x37
_PDF_MAX_OCTAL_DIGITS = 3
_PDF_TAB = 0x09
_PDF_BACKSPACE = 0x08
_PDF_FORMFEED = 0x0C


class DeterministicChatTextExtractor(ChatTextExtractorPort):
    """Извлекает только текст из документов чата без побочных эффектов."""

    def extract_text(self, content: bytes, *, filename: str, mime_type: str = '') -> str:
        """Безопасно извлечь текст из `.txt`/`.md`/`.csv`/`.docx`/`.pdf`."""
        del mime_type
        ext = PurePosixPath(filename.strip()).suffix.lower()
        if ext in {'.txt', '.md'}:
            return _decode_plain_text(content, filename=filename)
        if ext == '.csv':
            return extract_csv_text(content)[0]
        if ext == '.docx':
            return _extract_docx_text(content, filename=filename)
        if ext == '.pdf':
            return _extract_pdf_text(content, filename=filename)
        raise ChatAttachmentError(
            'Формат файла не поддерживается.',
            reason='extract_failed',
            details={'filename': filename},
        )


def _decode_plain_text(content: bytes, *, filename: str) -> str:
    """Декодировать текстовый файл в UTF-8 (с fallback на CP1251)."""
    for encoding in ('utf-8-sig', 'utf-8', 'cp1251'):
        try:
            return content.decode(encoding).replace('\x00', '')
        except UnicodeDecodeError:
            continue
    raise ChatAttachmentError(
        'Не удалось декодировать текстовый файл.',
        reason='extract_failed',
        details={'filename': filename},
    )


def _extract_docx_text(content: bytes, *, filename: str) -> str:
    """Извлечь текст абзацев из `.docx` (ZIP-контейнер `word/document.xml`)."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if 'word/document.xml' not in archive.namelist():
                raise ChatAttachmentError(
                    'В архиве .docx отсутствует word/document.xml.',
                    reason='extract_failed',
                    details={'filename': filename},
                )
            info = archive.getinfo('word/document.xml')
            if info.file_size > MAX_INFLATED_BYTES:
                raise ChatAttachmentError(
                    'Распакованное содержимое .docx превышает лимит.',
                    reason='extract_failed',
                    details={'filename': filename},
                )
            with archive.open('word/document.xml') as member:
                xml_bytes = member.read(MAX_INFLATED_BYTES + 1)
    except zipfile.BadZipFile as exc:
        raise ChatAttachmentError(
            'Повреждённый контейнер .docx.',
            reason='extract_failed',
            details={'filename': filename},
        ) from exc
    if len(xml_bytes) > MAX_INFLATED_BYTES:
        raise ChatAttachmentError(
            'Распакованное содержимое .docx превышает лимит.',
            reason='extract_failed',
            details={'filename': filename},
        )

    try:
        root = ET.fromstring(xml_bytes)  # noqa: S314 - локальный разбор текстовых узлов document.xml
    except ET.ParseError as exc:
        raise ChatAttachmentError(
            'Некорректный XML в word/document.xml.',
            reason='extract_failed',
            details={'filename': filename},
        ) from exc

    paragraphs: list[str] = []
    for elem in root.iter():
        if elem.tag.endswith('}p'):
            texts = [node.text for node in elem.iter() if node.tag.endswith('}t') and node.text]
            line = ''.join(texts).strip()
            if line:
                paragraphs.append(line)
    return '\n'.join(paragraphs)


def _extract_pdf_text(content: bytes, *, filename: str) -> str:
    """Извлечь текст PDF через `pypdf`, с детерминированным fallback."""
    if not content.startswith(b'%PDF'):
        raise ChatAttachmentError(
            'Файл с расширением .pdf не имеет заголовка %PDF.',
            reason='extract_failed',
            details={'filename': filename},
        )
    text = _extract_pdf_with_pypdf(content)
    if text.strip():
        return text
    return _extract_pdf_literals(content)


def _extract_pdf_with_pypdf(content: bytes) -> str:
    """Прочитать текст страниц через `pypdf`; пустая строка — повод для fallback."""
    try:
        pypdf_module = importlib.import_module('pypdf')
    except ImportError:
        return ''
    reader_cls = getattr(pypdf_module, 'PdfReader', None)
    if reader_cls is None:
        return ''
    if not _pdf_stream_count_within_limit(content):
        _log.warning('PDF: лимит числа потоков превышен, pypdf пропущен', extra={'max_streams': MAX_PDF_STREAMS})
        return ''
    try:
        reader = reader_cls(io.BytesIO(content))
        parts: list[str] = []
        total = 0
        for page in reader.pages[:MAX_PDF_PAGES]:
            remaining = MAX_PDF_CHARS - total
            if remaining <= 0:
                break
            page_text = (page.extract_text() or '')[:remaining]
            parts.append(page_text)
            total += len(page_text)
            if total >= MAX_PDF_CHARS:
                break
    except Exception:  # noqa: BLE001 - повреждённый PDF разбираем fallback-парсером
        return ''
    return '\n'.join(parts)[:MAX_PDF_CHARS]


def _pdf_stream_count_within_limit(content: bytes) -> bool:
    """Проверить число PDF-потоков до дорогого разбора."""
    return all(count <= MAX_PDF_STREAMS for count, _ in enumerate(re.finditer(rb'stream\r?\n', content), start=1))


def _extract_pdf_literals(content: bytes) -> str:
    """Fallback: текстовые литералы PDF с корректным декодированием escape-кодов."""
    chunks: list[str] = []
    total_chars = 0
    remaining_bytes = MAX_INFLATED_BYTES
    for streams, match in enumerate(
        re.finditer(rb'stream\r?\n(.*?)\r?\nendstream', content, flags=re.DOTALL),
        start=1,
    ):
        if streams > MAX_PDF_STREAMS:
            _log.warning('PDF: лимит числа потоков достигнут', extra={'streams': MAX_PDF_STREAMS})
            break
        if remaining_bytes <= 0 or total_chars >= MAX_PDF_LITERAL_CHARS:
            _log.warning(
                'PDF: лимит распакованного объёма достигнут',
                extra={'streams': streams - 1, 'inflated_bytes': MAX_INFLATED_BYTES - remaining_bytes},
            )
            break
        raw_stream = match.group(1)
        limit = min(remaining_bytes, MAX_INFLATED_BYTES)
        try:
            decompressor = zlib.decompressobj()
            decompressed = decompressor.decompress(raw_stream, limit)
        except zlib.error as exc:
            _log.debug(
                'PDF: поток не распакован, используется исходный фрагмент',
                extra={'streams': streams, 'error_type': type(exc).__name__},
            )
            decompressed = raw_stream[:limit]
        remaining_bytes -= len(decompressed)
        for text in _pdf_literal_texts(decompressed):
            if total_chars >= MAX_PDF_LITERAL_CHARS:
                break
            take = text[: MAX_PDF_LITERAL_CHARS - total_chars]
            chunks.append(take)
            total_chars += len(take)

    if not chunks:
        for text in _pdf_literal_texts(content[:MAX_INFLATED_BYTES]):
            if total_chars >= MAX_PDF_LITERAL_CHARS:
                break
            take = text[: MAX_PDF_LITERAL_CHARS - total_chars]
            chunks.append(take)
            total_chars += len(take)
    return '\n'.join(chunks)[:MAX_PDF_LITERAL_CHARS]


def _pdf_literal_texts(data: bytes) -> list[str]:
    """Достать литеральные и hex-строки PDF и декодировать их в Unicode."""
    chunks: list[str] = []
    for raw in re.findall(rb'\(([^()\\]*(?:\\.[^()\\]*)*)\)', data):
        text = _decode_pdf_bytes(_pdf_unescape(raw)).strip()
        if text:
            chunks.append(text)
    for raw_hex in re.findall(rb'<([0-9A-Fa-f\s]+)>', data):
        try:
            text = _decode_pdf_bytes(bytes.fromhex(raw_hex.decode('ascii'))).strip()
        except ValueError:
            continue
        if text:
            chunks.append(text)
    return chunks


def _pdf_unescape(raw: bytes) -> bytes:
    """Развернуть PDF-escape: octal, переводы строк, скобки, backslash."""
    out = bytearray()
    index = 0
    while index < len(raw):
        byte = raw[index]
        if byte != _PDF_BACKSLASH:
            out.append(byte)
            index += 1
            continue
        index += 1
        if index >= len(raw):
            break
        escaped = raw[index]
        if escaped in b'nrtbf':
            out.append(
                {
                    ord('n'): _PDF_LF,
                    ord('r'): _PDF_CR,
                    ord('t'): _PDF_TAB,
                    ord('b'): _PDF_BACKSPACE,
                    ord('f'): _PDF_FORMFEED,
                }[escaped]
            )
            index += 1
            continue
        if escaped in b'()\\':
            out.append(escaped)
            index += 1
            continue
        if escaped in b'\r\n':
            if escaped == _PDF_CR and index + 1 < len(raw) and raw[index + 1] == _PDF_LF:
                index += 1
            index += 1
            continue
        if _PDF_OCTAL_START <= escaped <= _PDF_OCTAL_END:
            digits = bytearray()
            while (
                index < len(raw)
                and len(digits) < _PDF_MAX_OCTAL_DIGITS
                and _PDF_OCTAL_START <= raw[index] <= _PDF_OCTAL_END
            ):
                digits.append(raw[index])
                index += 1
            out.append(int(digits.decode('ascii'), 8) & 0xFF)
            continue
        out.append(escaped)
        index += 1
    return bytes(out)


def _decode_pdf_bytes(raw: bytes) -> str:
    """Декодировать PDF-строку: UTF-16 BOM, UTF-8, затем CP1251."""
    if raw.startswith(b'\xfe\xff'):
        return raw[2:].decode('utf-16-be', errors='replace')
    if raw.startswith(b'\xff\xfe'):
        return raw[2:].decode('utf-16-le', errors='replace')
    for encoding in ('utf-8-sig', 'utf-8', 'cp1251'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode('latin-1', errors='replace')
