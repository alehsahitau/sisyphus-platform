"""Наведение на строки истории и файлов памяти.

Проверки фиксируют один контракт: у элементов, которые не кликабельны целиком,
наведение всё равно даёт видимый отклик фоном. Иначе список читается как
статичный текст, и пользователь не понимает, что строка разговора — ссылка.
"""

from __future__ import annotations

import json
from typing import Any

from src.ui_reflex.blocks.conversations import conversation_row
from src.ui_reflex.workspace.components.memory import _file_row

_CONVERSATION = {
    'conversation_id': 'conv-1',
    'title': 'Разбор задачи',
    'updated_at': '15.11 11:30',
    'updated_at_iso': '2026-11-15T11:30:00+00:00',
}

_MEMORY_FILE = {
    'path': 'MEMORY.md',
    'size_bytes': '12',
    'size_label': '12 Б',
    'is_core': '1',
    'is_selected': '1',
}


def _markup(component: Any) -> str:
    """Разметка компонента без экранирования кавычек."""
    return json.dumps(component.render(), default=str, ensure_ascii=False).replace('\\"', '"')


def test_history_row_reacts_to_hover() -> None:
    """Строка истории меняет фон при наведении: вся строка — ссылка."""
    # Act
    markup = _markup(conversation_row(_CONVERSATION, locale_var='ru', on_delete=None, variant='history'))

    # Assert
    assert '&:hover' in markup
    assert 'var(--sis-surface-muted-bg)' in markup


def test_memory_file_row_reacts_to_hover() -> None:
    """Строка файла памяти подсвечивается при наведении."""
    # Act
    markup = _markup(_file_row(_MEMORY_FILE))

    # Assert
    assert '&:hover' in markup
    assert 'var(--sis-surface-muted-bg)' in markup
