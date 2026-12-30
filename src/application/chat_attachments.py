"""Ограниченный безопасный импорт текстовых файлов как вложений черновика чата.

Вложение живёт в памяти черновика до явной отправки и передаётся в текст хода
как явно маркированные недоверенные данные (`<attached_file ...>`):
- сырые байты не попадают в `app.run_events`, историю и память;
- внешние хранилища документов и память не изменяются;
- изображения/скриншоты честно отклоняются (подтверждённого vision-пути нет);
- текст прогоняется через `scan_text`/`sanitize_untrusted_text` и жёсткие лимиты.
"""

from __future__ import annotations

import csv
import html
import io
import re
import uuid
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from src.application.errors import InvalidCommandError
from src.application.runs.turn import MAX_TURN_PROMPT_CHARS
from src.domain.security.injection_scanner import sanitize_untrusted_text, scan_text

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

__all__ = [
    'CHAT_ATTACHMENT_ACCEPT',
    'CHAT_ATTACHMENT_EXTENSIONS',
    'MAX_CHAT_ATTACHMENTS',
    'MAX_CHAT_ATTACHMENTS_TOTAL_CHARS',
    'MAX_CHAT_ATTACHMENT_BYTES',
    'MAX_CHAT_ATTACHMENT_CHARS',
    'MAX_CHAT_ATTACHMENT_PREVIEW_CHARS',
    'UNSUPPORTED_IMAGE_EXTENSIONS',
    'ChatAttachmentError',
    'ChatAttachmentService',
    'ChatTextExtractorPort',
    'ExtractedChatAttachment',
    'compose_prompt_with_attachments',
    'extract_csv_text',
    'format_attachment_size',
    'normalize_attachment_filename',
    'sanitize_attachment_text',
    'split_prompt_and_attachments',
]

#: Поддерживаемые текстовые и документные форматы вложений чата.
CHAT_ATTACHMENT_EXTENSIONS: frozenset[str] = frozenset({'.txt', '.md', '.csv', '.pdf', '.docx'})

#: Форматы изображений: отклоняются отдельной явной причиной (vision-путь не подтверждён).
UNSUPPORTED_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {'.png', '.jpg', '.jpeg', '.webp', '.gif', '.bmp', '.svg', '.heic', '.heif', '.tif', '.tiff', '.ico', '.avif'}
)

#: Accept-карта для `rx.upload.root`: соответствует `CHAT_ATTACHMENT_EXTENSIONS`.
CHAT_ATTACHMENT_ACCEPT: dict[str, list[str]] = {
    'text/plain': ['.txt'],
    'text/markdown': ['.md'],
    'text/csv': ['.csv'],
    'application/pdf': ['.pdf'],
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document': ['.docx'],
}

#: Не больше 3 файлов в одном черновике хода.
MAX_CHAT_ATTACHMENTS = 3

#: Не больше 1,5 МБ сырых байт на файл (3 × 1,5 МБ + multipart < 6 MiB `MAX_UPLOAD_BYTES`/nginx).
MAX_CHAT_ATTACHMENT_BYTES = 1_500_000

#: Максимум символов извлечённого текста из одного файла.
MAX_CHAT_ATTACHMENT_CHARS = 4_000

#: Суммарный бюджет символов всех вложений одного хода (с запасом под `MAX_TURN_PROMPT_CHARS`).
MAX_CHAT_ATTACHMENTS_TOTAL_CHARS = 8_000

#: Длина превью, показываемого пользователю в композере до отправки.
MAX_CHAT_ATTACHMENT_PREVIEW_CHARS = 600

#: Ограничения табличного разбора `.csv`, чтобы огромный файл не раздул память.
MAX_CSV_ROWS = 100
MAX_CSV_COLS = 30
MAX_CSV_CELL_CHARS = 200

_MAX_FILENAME_CHARS = 120
_CONTROL_CHARS_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]')
_CLOSING_TAG_RE = re.compile(r'</\s*attached_file\b', re.IGNORECASE)
_OPENING_TAG_RE = re.compile(r'<\s*attached_file\b', re.IGNORECASE)
_ATTACHED_FILE_BLOCK_RE = re.compile(
    r'<attached_file\s+filename="(?P<filename>[^"]*)"\s+format="(?P<format>[^"]*)"'
    r'(?:\s+truncated="(?P<truncated>true|false)")?\s+trust_level="untrusted_data">\n'
    r'(?P<body>.*?)\n</attached_file>',
    re.DOTALL,
)
_NON_PRINTABLE_RATIO_LIMIT = 0.15
_BYTES_PER_KB = 1024
_BYTES_PER_MB = 1024 * 1024
_MIN_PRINTABLE_ASCII = 32


class ChatAttachmentError(InvalidCommandError):
    """Отказ при валидации или безопасном извлечении вложения чата."""

    def __init__(self, message: str, *, reason: str, details: Mapping[str, Any] | None = None) -> None:
        """Сохранить причину и машинные детали отказа вложения."""
        payload: dict[str, Any] = {'reason': reason}
        if details:
            payload.update(details)
        super().__init__(message, details=payload)
        self.reason = reason


@runtime_checkable
class ChatTextExtractorPort(Protocol):
    """Порт безопасного детерминированного извлечения текста из документов."""

    def extract_text(self, content: bytes, *, filename: str, mime_type: str = '') -> str:
        """Извлечь UTF-8 текст из `.txt`/`.md`/`.pdf`/`.docx` без побочных эффектов."""


@dataclass(frozen=True, slots=True)
class ExtractedChatAttachment:
    """Проверенное и ограниченное текстовое вложение черновика чата."""

    attachment_id: str
    filename: str
    extension: str
    size_bytes: int
    text: str
    preview: str
    char_count: int
    truncated: bool
    injection_flagged: bool


def normalize_attachment_filename(raw: str) -> str:
    """Оставить только безопасное базовое имя файла без путей и управляющих символов."""
    cleaned = _CONTROL_CHARS_RE.sub('', str(raw or '')).strip()
    if not cleaned:
        return 'attachment'
    posix_name = PurePosixPath(cleaned).name
    base = PureWindowsPath(posix_name).name.strip()
    if not base:
        return 'attachment'
    if len(base) <= _MAX_FILENAME_CHARS:
        return base
    suffix = PurePosixPath(base).suffix
    keep = max(1, _MAX_FILENAME_CHARS - len(suffix))
    return f'{base[:keep]}{suffix}'


def format_attachment_size(size_bytes: int) -> str:
    """Человекочитаемый размер файла в байтах/КБ/МБ."""
    size = max(0, int(size_bytes))
    if size < _BYTES_PER_KB:
        return f'{size} B'
    if size < _BYTES_PER_MB:
        return f'{size / _BYTES_PER_KB:.1f} KB'
    return f'{size / _BYTES_PER_MB:.1f} MB'


def _decode_text_bytes(content: bytes) -> str:
    """Декодировать UTF-8/CP1251 и отсеять очевидные бинарные файлы."""
    if b'\x00' in content:
        raise ChatAttachmentError(
            'Бинарные файлы не поддерживаются.',
            reason='extract_failed',
        )
    text: str | None = None
    for encoding in ('utf-8-sig', 'utf-8', 'cp1251'):
        try:
            text = content.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ChatAttachmentError(
            'Не удалось декодировать текстовый файл.',
            reason='extract_failed',
        )
    if text:
        non_printable = sum(1 for ch in text if ord(ch) < _MIN_PRINTABLE_ASCII and ch not in {'\n', '\r', '\t'})
        if non_printable / len(text) > _NON_PRINTABLE_RATIO_LIMIT:
            raise ChatAttachmentError(
                'Файл содержит бинарные данные.',
                reason='extract_failed',
            )
    return text.replace('\r\n', '\n').replace('\r', '\n')


def extract_csv_text(content: bytes) -> tuple[str, bool]:
    """Безопасно извлечь ограниченный табличный текст из `.csv`.

    Returns:
        Пара `(text, truncated)`: извлечённый текст и признак обрезки по строкам/колонкам.
    """
    decoded = _decode_text_bytes(content)
    if not decoded.strip():
        return '', False
    sample = decoded[:4096]
    delimiter = ','
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=',;\t|')
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = ';' if sample.count(';') > sample.count(',') else ','

    reader = csv.reader(io.StringIO(decoded), delimiter=delimiter)
    lines: list[str] = []
    truncated = False
    for row_index, row in enumerate(reader):
        if row_index >= MAX_CSV_ROWS:
            truncated = True
            break
        if len(row) > MAX_CSV_COLS:
            truncated = True
        cells: list[str] = []
        for raw_cell in row[:MAX_CSV_COLS]:
            cell = _CONTROL_CHARS_RE.sub(' ', raw_cell).replace('\n', ' ').strip()
            if len(cell) > MAX_CSV_CELL_CHARS:
                cell = cell[:MAX_CSV_CELL_CHARS].rstrip() + '…'
                truncated = True
            cells.append(cell)
        if any(cells):
            lines.append(' | '.join(cells))
    return '\n'.join(lines), truncated


def sanitize_attachment_text(raw: str) -> tuple[str, bool]:
    """Очистить извлечённый текст от управляющих символов, тегов-разделителей и инъекций."""
    normalized = _CONTROL_CHARS_RE.sub('', raw).replace('\r\n', '\n').replace('\r', '\n')
    scan = scan_text(normalized)
    flagged = bool(scan.findings)
    sanitized = sanitize_untrusted_text(normalized) if flagged else normalized
    sanitized = _CLOSING_TAG_RE.sub('<\\/attached_file', sanitized)
    sanitized = _OPENING_TAG_RE.sub('<\\attached_file', sanitized)
    return sanitized.strip(), flagged


def _preview_excerpt(text: str, *, limit: int = MAX_CHAT_ATTACHMENT_PREVIEW_CHARS) -> str:
    """Короткий фрагмент извлечённого текста для предпросмотра перед отправкой."""
    if len(text) <= limit:
        return text
    return text[: max(1, limit - 1)].rstrip() + '…'


def _escape_attr(value: str) -> str:
    """Экранировать значение XML-подобного атрибута тега вложения."""
    return value.replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;').replace('>', '&gt;')


def compose_prompt_with_attachments(
    prompt: str,
    attachments: Sequence[Mapping[str, Any]],
    *,
    max_prompt_chars: int = MAX_TURN_PROMPT_CHARS,
) -> str:
    """Собрать итоговый текст хода с явно маркированными блоками текстовых вложений.

    Вложения добавляются как недоверенные данные (`<attached_file ...>`) и
    строго укладываются в `max_prompt_chars`. Сырые байты сюда не попадают.
    """
    base_prompt = str(prompt or '').strip()
    if not attachments:
        return base_prompt
    blocks: list[str] = []
    for item in attachments:
        text = str(item.get('text') or '').strip()
        if not text:
            continue
        filename = normalize_attachment_filename(str(item.get('filename') or 'attachment'))
        ext = str(item.get('extension') or '').lstrip('.') or 'txt'
        safe_text, _ = sanitize_attachment_text(text)
        if not safe_text:
            continue
        truncated_attr = ' truncated="true"' if bool(item.get('truncated')) else ''
        blocks.append(
            f'<attached_file filename="{_escape_attr(filename)}" format="{_escape_attr(ext)}"'
            f'{truncated_attr} trust_level="untrusted_data">\n'
            f'{safe_text}\n'
            f'</attached_file>'
        )
    if not blocks:
        return base_prompt
    composed = f'{base_prompt}\n\n' + '\n\n'.join(blocks) if base_prompt else '\n\n'.join(blocks)
    if len(composed) > max_prompt_chars:
        raise ChatAttachmentError(
            'Текст сообщения вместе с вложениями превышает лимит хода.',
            reason='prompt_too_large',
            details={'limit': max_prompt_chars, 'length': len(composed)},
        )
    return composed


def split_prompt_and_attachments(prompt: str) -> tuple[str, list[dict[str, str]]]:
    """Отделить видимый текст реплики от служебных блоков `<attached_file ...>`.

    Используется в UI-проекции, истории и редакторе переписывания, чтобы
    пользователь видел свой текст и чипы файлов вместо сырого XML.
    """
    raw = str(prompt or '')
    if '<attached_file ' not in raw:
        return raw, []
    attachments: list[dict[str, str]] = []

    def _collect(match: re.Match[str]) -> str:
        filename = normalize_attachment_filename(html.unescape(match.group('filename')))
        ext = html.unescape(match.group('format')).lstrip('.') or 'txt'
        truncated = '1' if match.group('truncated') == 'true' else '0'
        attachments.append({'filename': filename, 'format': ext, 'truncated': truncated})
        return ''

    cleaned = _ATTACHED_FILE_BLOCK_RE.sub(_collect, raw).strip()
    if not attachments:
        return raw, []
    return cleaned, attachments


class ChatAttachmentService:
    """Сервис проверки и детерминированного извлечения текстовых вложений чата."""

    def __init__(self, document_extractor: ChatTextExtractorPort) -> None:
        """Создать сервис извлечения поверх порта извлечения текста документов."""
        self._document_extractor = document_extractor

    def extract(
        self,
        content: bytes,
        *,
        filename: str,
        mime_type: str = '',
        existing_count: int = 0,
        existing_chars: int = 0,
    ) -> ExtractedChatAttachment:
        """Проверить файл и извлечь ограниченный санитизированный текст для превью.

        Args:
            content: Сырые байты загруженного файла (в памяти, без записи в БД).
            filename: Исходное имя файла.
            mime_type: Необязательный MIME-тип.
            existing_count: Сколько файлов уже прикреплено к текущему черновику.
            existing_chars: Сколько символов уже занято прикреплёнными файлами.

        Returns:
            `ExtractedChatAttachment` с санитизированным текстом и коротким превью.

        Raises:
            ChatAttachmentError: Формат, размер, бюджет или содержимое не прошли проверку.
        """
        if existing_count >= MAX_CHAT_ATTACHMENTS:
            raise ChatAttachmentError(
                'Достигнут лимит вложений для одного сообщения.',
                reason='too_many_files',
                details={'limit': MAX_CHAT_ATTACHMENTS},
            )
        safe_name = normalize_attachment_filename(filename)
        ext = PurePosixPath(safe_name).suffix.lower()
        if ext in UNSUPPORTED_IMAGE_EXTENSIONS or mime_type.lower().startswith('image/'):
            raise ChatAttachmentError(
                'Изображения и скриншоты пока не поддерживаются: подтверждённого vision-пути нет.',
                reason='unsupported_image',
                details={'filename': safe_name, 'extension': ext},
            )
        if ext not in CHAT_ATTACHMENT_EXTENSIONS:
            raise ChatAttachmentError(
                'Формат файла не поддерживается. Поддерживаются: .txt, .md, .csv, .pdf, .docx.',
                reason='unsupported_format',
                details={'filename': safe_name, 'extension': ext},
            )
        if not content:
            raise ChatAttachmentError(
                'Файл пуст.',
                reason='empty_file',
                details={'filename': safe_name},
            )
        if len(content) > MAX_CHAT_ATTACHMENT_BYTES:
            raise ChatAttachmentError(
                'Файл превышает допустимый размер.',
                reason='file_too_large',
                details={'filename': safe_name, 'limit': MAX_CHAT_ATTACHMENT_BYTES},
            )
        remaining_budget = MAX_CHAT_ATTACHMENTS_TOTAL_CHARS - max(0, int(existing_chars))
        if remaining_budget <= 0:
            raise ChatAttachmentError(
                'Превышен общий лимит текста вложений для одного сообщения.',
                reason='total_chars_exceeded',
                details={'limit': MAX_CHAT_ATTACHMENTS_TOTAL_CHARS},
            )

        csv_truncated = False
        if ext == '.csv':
            raw_text, csv_truncated = extract_csv_text(content)
        else:
            raw_text = self._document_extractor.extract_text(content, filename=safe_name, mime_type=mime_type)

        sanitized, flagged = sanitize_attachment_text(raw_text)
        if not sanitized:
            raise ChatAttachmentError(
                'Не удалось извлечь читаемый текст из файла.',
                reason='empty_text',
                details={'filename': safe_name},
            )

        char_limit = min(MAX_CHAT_ATTACHMENT_CHARS, remaining_budget)
        truncated = csv_truncated
        if len(sanitized) > char_limit:
            sanitized = sanitized[: max(1, char_limit - 1)].rstrip() + '…'
            truncated = True

        return ExtractedChatAttachment(
            attachment_id=f'att_{uuid.uuid4().hex[:10]}',
            filename=safe_name,
            extension=ext,
            size_bytes=len(content),
            text=sanitized,
            preview=_preview_excerpt(sanitized),
            char_count=len(sanitized),
            truncated=truncated,
            injection_flagged=flagged,
        )
