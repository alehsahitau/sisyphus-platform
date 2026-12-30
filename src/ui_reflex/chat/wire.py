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

from src.ui_reflex.charts.plotly_spec import extract_plotly_charts, strip_plotly_blocks_streaming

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
    """Привести элементы ленты к форме reactive-цикла: citations и charts.

    Проекция и view оставляют поля необязательными; в состоянии UI у каждого
    сообщения должен существовать `charts` (у вопроса — пустой список), а у
    ответа ассистента — `citations`. Валидные plotly-блоки вырезаются из
    markdown ответа в `charts`; потоковый ответ графиков не рисует.
    """
    items: list[dict[str, Any]] = []
    for item in timeline:
        if item.get('kind') != 'message':
            items.append(item)
            continue
        normalized = dict(item)
        if normalized.get('role') == 'assistant':
            raw = normalized.get('citations')
            normalized['citations'] = (
                [dict(entry) for entry in raw if isinstance(entry, dict)] if isinstance(raw, list) else []
            )
            if normalized.get('streaming') == '1':
                normalized['text'] = ''
                normalized['charts'] = []
            else:
                stripped, charts = extract_plotly_charts(str(normalized.get('text') or ''))
                normalized['text'] = stripped
                normalized['charts'] = charts
        else:
            normalized['charts'] = []
        items.append(normalized)
    return items


def split_streaming_timeline(
    timeline: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], str, str]:
    """Вынести растущие текст и рассуждения потокового ответа из ленты.

    Полный `text` и `reasoning` в проекции и серверном view сохраняются:
    меняется только канал публикации в `rx.State`. Возвращает копию списка,
    где у потокового элемента оба поля пусты, и сами значения отдельно;
    plotly-блоки из потокового текста скрыты до финального сообщения.
    """
    items = list(timeline)
    for index, item in enumerate(items):
        if item.get('kind') == 'message' and item.get('streaming') == '1':
            streaming_text = strip_plotly_blocks_streaming(str(item.get('text') or ''))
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
