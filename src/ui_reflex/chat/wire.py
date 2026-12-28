"""Публикация ленты и скаляров диалога в `rx.State` без лишних копий.

`timeline` пересобирается на каждую дельту целиком; если публиковать его
вместе с новым текстом, клиент получает всю историю переписки на каждый токен.
Потоковые текст ответа и рассуждения уходят отдельными скалярными переменными
`streaming_text`/`streaming_reasoning`, а сам элемент ленты остаётся неизменным.
Скалярные поля сравниваются перед присваиванием, чтобы холостой опрос не гнал
дельту.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.ui_reflex.projection import ChatView

__all__ = [
    'SCALAR_FIELDS',
    'normalize_timeline_citations',
    'split_streaming_timeline',
    'sync_text',
    'sync_wire_timeline',
]

#: Скалярные поля проекции, публикуемые без пересылки списков.
SCALAR_FIELDS: tuple[str, ...] = (
    'status',
    'notice',
    'notice_kind',
    'activity_summary',
    'activity_summary_short',
    'activity_severity',
    'activity_announce',
    'activity_hidden_count',
    'answer_caveat',
)


def normalize_timeline_citations(timeline: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Добавить пустой список citations ответам без источников для reactive-цикла.

    Проекция и view оставляют поле необязательным; в состоянии UI ключ должен
    существовать у каждого ответа ассистента, иначе `rx.foreach` по нему
    компилируется в чтение отсутствующего свойства.
    """
    items: list[dict[str, Any]] = []
    for item in timeline:
        if item.get('kind') == 'message' and item.get('role') == 'assistant':
            raw = item.get('citations')
            citations = [dict(entry) for entry in raw if isinstance(entry, dict)] if isinstance(raw, list) else []
            if item.get('citations') != citations:
                items.append({**item, 'citations': citations})
                continue
        items.append(item)
    return items


def split_streaming_timeline(
    timeline: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str, str]:
    """Вынести растущие текст и рассуждения потокового ответа из ленты.

    Полный `text` и `reasoning` в проекции и серверном view сохраняются:
    меняется только канал публикации в `rx.State`. Возвращает копию списка,
    где у потокового элемента оба поля пусты, и сами значения отдельно.
    """
    items = list(timeline)
    for index, item in enumerate(items):
        if item.get('kind') == 'message' and item.get('streaming') == '1':
            streaming_text = str(item.get('text') or '')
            streaming_reasoning = str(item.get('reasoning') or '')
            # Меняем только саму потоковую строку: остальные элементы ленты
            # переиспользуются без копирования, пока их содержимое не изменилось.
            items[index] = {**item, 'text': '', 'reasoning': ''}
            return items, streaming_text, streaming_reasoning
    return items, '', ''


def sync_wire_timeline(view: ChatView, state: Any) -> bool:
    """Опубликовать ленту и потоковые скаляры; `True`, если что-то изменилось."""
    timeline, streaming_text, streaming_reasoning = split_streaming_timeline(view.timeline)
    timeline = normalize_timeline_citations(timeline)
    changed = False
    if streaming_text != state.streaming_text:
        state.streaming_text = streaming_text
        changed = True
    if streaming_reasoning != state.streaming_reasoning:
        state.streaming_reasoning = streaming_reasoning
        changed = True
    if timeline != state.timeline:
        state.timeline = timeline
        changed = True
    return changed


def sync_text(view: ChatView, state: Any) -> None:
    """Скопировать скалярные поля проекции в state только при изменении."""
    for name in SCALAR_FIELDS:
        value = getattr(view, name)
        if value != getattr(state, name):
            setattr(state, name, value)
