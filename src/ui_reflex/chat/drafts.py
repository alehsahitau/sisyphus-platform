"""Черновики композера по разговорам: JSON-карта в UI-состоянии.

Композер показывает один активный `draft`, но при переключении разговоров,
разделов и нового чата текст не должен ни исчезать, ни переезжать в чужой
диалог. Карта остаётся backend-only: в браузер уходит только активный черновик,
остальные тексты не покидают серверное состояние сессии.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    'DRAFT_NEW_KEY',
    'active_key',
    'clear_current',
    'clear_key',
    'restore',
    'store',
]

#: Ключ черновика для ещё не созданного разговора.
DRAFT_NEW_KEY = 'new'


def active_key(state: Any) -> str:
    """Ключ текущего черновика: идентификатор разговора либо `'new'`."""
    conversation_id = str(getattr(state, '_conversation_id', '') or '')
    return conversation_id or DRAFT_NEW_KEY


def _drafts(state: Any) -> dict[str, str]:
    """Копия карты черновиков: присваивание новым словарём будит состояние."""
    return dict(getattr(state, '_drafts', {}) or {})


def store(state: Any) -> None:
    """Сохранить активный черновик под текущим ключом (пустой — удалить)."""
    drafts = _drafts(state)
    key = active_key(state)
    value = str(getattr(state, 'draft', '') or '')
    if value:
        if drafts.get(key) != value:
            drafts[key] = value
            state._drafts = drafts
        return
    if key in drafts:
        drafts.pop(key)
        state._drafts = drafts


def restore(state: Any, conversation_id: str) -> None:
    """Показать сохранённый черновик разговора (или нового чата)."""
    key = str(conversation_id or '') or DRAFT_NEW_KEY
    state.draft = _drafts(state).get(key, '')


def clear_key(state: Any, conversation_id: str) -> None:
    """Удалить черновик конкретного разговора или слота нового чата."""
    key = str(conversation_id or '') or DRAFT_NEW_KEY
    drafts = _drafts(state)
    if key not in drafts:
        return
    drafts.pop(key)
    state._drafts = drafts


def clear_current(state: Any) -> None:
    """Очистить активный черновик после отправки или отказа от него."""
    clear_key(state, active_key(state))
    state.draft = ''
