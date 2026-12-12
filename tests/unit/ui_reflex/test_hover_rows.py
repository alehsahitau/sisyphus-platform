"""Наведение на строки истории и карточки памяти.

Проверки фиксируют один контракт: у элементов, которые не кликабельны целиком,
наведение всё равно даёт видимый отклик фоном. Иначе список читается как
статичный текст, и пользователь не понимает, что строка разговора — ссылка.
"""

from __future__ import annotations

import json
from typing import Any

from src.ui_reflex.blocks.conversations import conversation_row
from src.ui_reflex.workspace.components.memory import _memory_card

_CONVERSATION = {
    'conversation_id': 'conv-1',
    'title': 'Разбор резюме',
    'updated_at': '15.11 11:30',
    'updated_at_iso': '2026-11-15T11:30:00+00:00',
}

_MEMORY = {
    'memory_id': 'mem-1',
    'logical_id': 'mem-1',
    'revision': '1',
    'kind': 'semantic',
    'kind_label': 'предпочтение',
    'content': 'Ищет удалённую работу',
    'value_text': 'удалённая работа',
    'slot_key': '',
    'status': 'active',
    'status_label': 'применяется',
    'confirmation': 'confirmed',
    'scope': 'user:u1',
    'origin': 'conversation',
    'is_pinned': '0',
    'is_candidate': '0',
    'is_historical': '0',
    'observed_at': '15.11 06:00',
    'observed_at_iso': '2026-11-15T06:00:00+00:00',
    'valid_from': '',
    'valid_from_iso': '',
    'valid_to': '',
    'valid_to_iso': '',
    'source_ref': '',
    'source_refs_text': '',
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


def test_memory_card_reacts_to_hover() -> None:
    """Карточка памяти подсвечивается при наведении, оставаясь некликабельной."""
    # Act
    markup = _markup(_memory_card(_MEMORY))

    # Assert
    assert '&:hover' in markup
    assert 'var(--sis-surface-muted-bg)' in markup
