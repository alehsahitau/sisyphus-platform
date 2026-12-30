"""Состояние ограниченных текстовых вложений черновика чата (`rx.State` mixin).

Вложения живут только в памяти черновика до явной отправки: загрузка никогда
не отправляет ход автоматически, не пишет бинарные байты в `app.run_events` и
не изменяет память или внешние хранилища документов.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any

import reflex as rx

from src.application.chat_attachments import (
    MAX_CHAT_ATTACHMENT_BYTES,
    MAX_CHAT_ATTACHMENTS,
    MAX_CHAT_ATTACHMENTS_TOTAL_CHARS,
    ChatAttachmentError,
    ExtractedChatAttachment,
    compose_prompt_with_attachments,
    format_attachment_size,
)
from src.bootstrap import get_app_container
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n import DEFAULT_LOCALE, resolve

__all__ = ['ChatAttachmentsState', 'format_attachment_error']

_log = get_logger(__name__)

#: Соответствие машинной причины `ChatAttachmentError` и ключа i18n.
_ERROR_REASON_KEYS: dict[str, str] = {
    'unsupported_image': 'chat.attachments.error_unsupported_image',
    'unsupported_format': 'chat.attachments.error_unsupported_format',
    'empty_file': 'chat.attachments.error_empty_file',
    'file_too_large': 'chat.attachments.error_file_too_large',
    'too_many_files': 'chat.attachments.error_too_many_files',
    'total_chars_exceeded': 'chat.attachments.error_total_chars_exceeded',
    'empty_text': 'chat.attachments.error_empty_text',
    'extract_failed': 'chat.attachments.error_extract_failed',
    'prompt_too_large': 'chat.attachments.error_prompt_too_large',
}


def format_attachment_error(exc: ChatAttachmentError, locale: str) -> str:
    """Перевести машинный код отказа вложения в понятное сообщение для пользователя."""
    key = _ERROR_REASON_KEYS.get(exc.reason, 'chat.attachments.error_extract_failed')
    details = exc.details if isinstance(exc.details, dict) else {}
    params: dict[str, Any] = {
        'filename': str(details.get('filename') or 'file'),
        'limit': details.get('limit', MAX_CHAT_ATTACHMENTS),
    }
    if exc.reason == 'total_chars_exceeded':
        params['limit'] = details.get('limit', MAX_CHAT_ATTACHMENTS_TOTAL_CHARS)
    return resolve(key, locale, **params)


def _attachment_to_row(item: ExtractedChatAttachment) -> dict[str, Any]:
    """Сериализовать извлечённое вложение в JSON-примитивы состояния Reflex."""
    return {
        'id': item.attachment_id,
        'filename': item.filename,
        'extension': item.extension.lstrip('.'),
        'size_label': format_attachment_size(item.size_bytes),
        'char_count': item.char_count,
        'preview': item.preview,
        'text': item.text,
        'truncated': item.truncated,
        'injection_flagged': item.injection_flagged,
    }


def _attachment_fingerprint(rows: Sequence[Mapping[str, Any]]) -> tuple[tuple[str, str, int], ...]:
    """Стабильный слепок списка вложений для проверки гонок при отправке."""
    return tuple(
        (str(item.get('id') or ''), str(item.get('filename') or ''), int(item.get('char_count') or 0)) for item in rows
    )


class ChatAttachmentsState(rx.State, mixin=True):
    """Ограниченные съёмные текстовые вложения к черновику основного чата."""

    #: Список проверенных текстовых вложений черновика (только JSON-примитивы, без байт).
    chat_attachments: list[dict[str, Any]] = []  # noqa: RUF012 - class-level state Reflex
    #: Последняя ошибка проверки/извлечения вложения для показа в поповере.
    attachment_error: str = ''

    @rx.var
    def has_chat_attachments(self) -> bool:
        """Есть ли в черновике прикреплённые текстовые файлы."""
        return bool(self.chat_attachments)

    @rx.var
    def chat_attachment_count(self) -> int:
        """Сколько файлов прикреплено к черновику."""
        return len(self.chat_attachments)

    @rx.var
    def chat_attachments_total_chars(self) -> int:
        """Суммарное число символов извлечённого текста вложений."""
        return sum(int(item.get('char_count') or 0) for item in self.chat_attachments)

    async def _read_single_attachment(
        self,
        upload: rx.UploadFile,
        *,
        service: Any,
        existing_count: int,
        existing_chars: int,
    ) -> dict[str, Any]:
        """Прочитать ограниченный поток файла и детерминированно извлечь текст."""
        raw_name = str(getattr(upload, 'name', '') or getattr(upload, 'filename', '') or '')
        mime_type = str(getattr(upload, 'content_type', '') or '')
        content = await upload.read(MAX_CHAT_ATTACHMENT_BYTES + 1)
        if not isinstance(content, (bytes, bytearray)):
            raise ChatAttachmentError('Некорректный поток файла.', reason='extract_failed')
        raw_bytes = bytes(content)
        if len(raw_bytes) > MAX_CHAT_ATTACHMENT_BYTES:
            raise ChatAttachmentError(
                'Файл превышает допустимый размер.',
                reason='file_too_large',
                details={'filename': raw_name or 'file', 'limit': MAX_CHAT_ATTACHMENT_BYTES},
            )
        extracted = await asyncio.to_thread(
            service.extract,
            raw_bytes,
            filename=raw_name,
            mime_type=mime_type,
            existing_count=existing_count,
            existing_chars=existing_chars,
        )
        return _attachment_to_row(extracted)

    @rx.event
    async def upload_chat_attachments(self, files: list[rx.UploadFile]) -> None:
        """Проверить и извлечь текст загруженных файлов для превью без автоотправки."""
        from src.ui_reflex.workspace.support import ensure_principal  # noqa: PLC0415 - разрыв цикла импортов

        locale = str(getattr(self, 'locale', DEFAULT_LOCALE) or DEFAULT_LOCALE)
        notify = getattr(self, '_notify', None)
        supports = getattr(self, 'supports_file_attachments', None)
        if not callable(supports) or not supports():
            return
        user_id = await ensure_principal(self)
        if user_id is None:
            message = resolve('chat.attachments.error_auth_required', locale)
            self.attachment_error = message
            if callable(notify):
                notify(message, 'error')
            return
        if not files:
            return

        service = get_app_container().chat_attachment_service
        current = [dict(item) for item in self.chat_attachments]
        total_chars = sum(int(item.get('char_count') or 0) for item in current)
        last_error = ''

        for upload in files:
            try:
                row = await self._read_single_attachment(
                    upload,
                    service=service,
                    existing_count=len(current),
                    existing_chars=total_chars,
                )
            except ChatAttachmentError as exc:
                last_error = format_attachment_error(exc, locale)
                _log.info(
                    'reflex: вложение чата отклонено',
                    extra={'user_id': user_id, 'reason': exc.reason},
                )
                continue
            except Exception as exc:  # noqa: BLE001 - сбой чтения не должен ронять чат
                last_error = resolve('chat.attachments.error_upload_failed', locale)
                _log.warning(
                    'reflex: не удалось прочитать вложение чата',
                    extra={'user_id': user_id, 'error_type': type(exc).__name__},
                )
                continue
            current.append(row)
            total_chars += int(row['char_count'])

        self.chat_attachments = current
        self.attachment_error = last_error
        if last_error and callable(notify):
            notify(last_error, 'error')

    @rx.event
    def handle_chat_attachment_rejected(self, rejected: list[dict[str, Any]] | None = None) -> None:
        """Показать локализованную причину клиентского отказа dropzone."""
        locale = str(getattr(self, 'locale', DEFAULT_LOCALE) or DEFAULT_LOCALE)
        notify = getattr(self, '_notify', None)
        message = resolve('chat.attachments.error_drop_rejected', locale)
        if rejected:
            first = rejected[0] if isinstance(rejected[0], Mapping) else {}
            errors = first.get('errors') if isinstance(first, Mapping) else None
            code = ''
            if isinstance(errors, list) and errors and isinstance(errors[0], Mapping):
                code = str(errors[0].get('code') or '')
            if code == 'file-too-large':
                message = resolve('chat.attachments.error_file_too_large', locale, filename='file')
            elif code == 'too-many-files':
                message = resolve('chat.attachments.error_too_many_files', locale, limit=MAX_CHAT_ATTACHMENTS)
        self.attachment_error = message
        if callable(notify):
            notify(message, 'error')

    @rx.event
    def remove_chat_attachment(self, attachment_id: str) -> None:
        """Удалить одно вложение из черновика по его идентификатору."""
        target = str(attachment_id or '').strip()
        if not target:
            return
        self.chat_attachments = [item for item in self.chat_attachments if str(item.get('id') or '') != target]
        self.attachment_error = ''

    @rx.event
    def clear_chat_attachments(self) -> None:
        """Снять все файловые вложения с черновика."""
        self.chat_attachments = []
        self.attachment_error = ''

    def reset_chat_attachments(self) -> None:
        """Сбросить вложения при смене разговора, новом чате или утрате сессии."""
        self.chat_attachments = []
        self.attachment_error = ''

    def snapshot_chat_attachments(self) -> tuple[dict[str, Any], ...]:
        """Снимок текущих вложений до `await` при отправке хода."""
        return tuple(dict(item) for item in self.chat_attachments)

    def clear_chat_attachments_if_unchanged(self, snapshot: Sequence[Mapping[str, Any]]) -> None:
        """Очистить вложения после успешного принятия хода, если пользователь не менял список."""
        if _attachment_fingerprint(self.chat_attachments) == _attachment_fingerprint(snapshot):
            self.chat_attachments = []
            self.attachment_error = ''

    def compose_prompt_for_attachments(self, prompt: str, snapshot: Sequence[Mapping[str, Any]]) -> str:
        """Добавить извлечённый текст вложений ПОСЛЕ текста пользователя."""
        return compose_prompt_with_attachments(prompt, snapshot)
