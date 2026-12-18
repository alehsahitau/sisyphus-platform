# mypy: disable-error-code="call-arg,operator,unused-ignore"
"""UI лайков/дизлайков: восстановление после reload и переключение оценки."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import reflex as rx

from src.application.conversations.dto import ConversationPage, ConversationRecord, MessageRecord
from src.application.runs.dto import ConversationRunState
from src.ui_reflex.chat.components import _copy_button, _feedback_button, _message_bubble
from src.ui_reflex.chat.feedback import current_rating, rating_target, with_rating
from src.ui_reflex.chat.state import ChatState

if TYPE_CHECKING:
    import pytest

_USER = 'usr_owner'
_NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)


class _Query:
    """Запрос, возвращающий заранее заданное значение."""

    def __init__(self, value: Any = None) -> None:
        self._value = value
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return self._value


def _page() -> ConversationPage:
    conversation = ConversationRecord(
        conversation_id='conv-1',
        user_id=_USER,
        thread_id='conv-1',
        title='Чат',
        created_at=_NOW,
        updated_at=_NOW,
    )
    return ConversationPage(
        conversation=conversation,
        messages=(
            MessageRecord(
                conversation_id='conv-1',
                message_id='m1',
                run_id='run-1',
                role='user',
                content='Вопрос',
            ),
            MessageRecord(
                conversation_id='conv-1',
                message_id='m2',
                run_id='run-1',
                role='assistant',
                content='Ответ',
            ),
        ),
    )


def _chat() -> ChatState:
    return ChatState(_reflex_internal_init=True, init_substates=False)


async def _principal(_: Any) -> str:
    return _USER


async def _noop(*_: Any, **__: Any) -> None:
    return None


async def test_open_conversation_merges_saved_feedback(monkeypatch: pytest.MonkeyPatch) -> None:
    """После reload оценка возвращается из БД вместе с сообщениями."""
    container = SimpleNamespace(
        get_conversation_page_query=_Query(_page()),
        get_conversation_run_query=_Query(ConversationRunState()),
        list_message_feedback_query=_Query({'run-1': -1}),
        list_conversation_shares_query=_Query(()),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, '_load_conversations', _noop)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)
    state = _chat()

    await anext(state._open_conversation('conv-1', force=True), None)

    assert state._messages[-1]['run_id'] == 'run-1'
    assert state._messages[-1]['rating'] == '-1'


def test_current_rating_ignores_user_message_of_same_run() -> None:
    """Оценка запуска читается с ответа ассистента, а не с вопроса пользователя."""
    messages = [
        {'role': 'user', 'text': 'Вопрос', 'caveat': '', 'run_id': 'run-1', 'rating': '1'},
        {'role': 'assistant', 'text': 'Ответ', 'caveat': '', 'run_id': 'run-1', 'rating': '-1'},
    ]

    assert current_rating(messages, 'run-1') == '-1'
    assert rating_target(messages, run_id='run-1', rating='-1') == 0
    assert rating_target(messages, run_id='run-1', rating='1') == 1


def test_with_rating_updates_only_assistant_message() -> None:
    """Подтверждённая сервером оценка не пишется в строку вопроса с тем же run_id."""
    messages = [
        {'role': 'user', 'text': 'Вопрос', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
        {'role': 'assistant', 'text': 'Ответ', 'caveat': '', 'run_id': 'run-1', 'rating': '0'},
    ]

    updated = with_rating(messages, run_id='run-1', effective=1)

    assert [item.get('rating') for item in updated] == ['0', '1']
    assert updated[0] is messages[0]


def test_user_only_message_is_not_a_rating_target() -> None:
    """Если ответа ассистента нет, оценка остаётся нулевой."""
    messages = [{'role': 'user', 'text': 'Вопрос', 'caveat': '', 'run_id': 'run-1', 'rating': '1'}]

    assert current_rating(messages, 'run-1') == '0'
    assert rating_target(messages, run_id='run-1', rating='1') == 1
    assert with_rating(messages, run_id='run-1', effective=-1)[0]['rating'] == '1'


async def test_rate_message_sets_and_toggles_feedback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Клик ставит оценку, повторный клик снимает её."""
    state = _chat()
    state._conversation_id = 'conv-1'
    state._messages = [{'role': 'assistant', 'text': 'Ответ', 'caveat': '', 'run_id': 'run-1', 'rating': '0'}]
    calls: list[int] = []

    async def _execute(**kwargs: Any) -> int:
        calls.append(kwargs['rating'])
        return int(kwargs['rating'])

    container = SimpleNamespace(rate_assistant_message_use_case=SimpleNamespace(execute=_execute))
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    await state.rate_message('run-1', '1')
    assert state._messages[-1]['rating'] == '1'

    await state.rate_message('run-1', '1')
    assert state._messages[-1]['rating'] == '0'
    assert calls == [1, 0]


def test_assistant_bubble_has_feedback_controls() -> None:
    """У ответа ассистента есть обе кнопки; у вопроса — нет."""
    assistant = _message_bubble({'role': 'assistant', 'text': 'Ответ', 'caveat': '', 'run_id': 'run-1', 'rating': '0'})
    assert isinstance(assistant, rx.Component)
    assert 'data-feedback' in str(assistant)
    assert 'LucideThumbsUp' in str(assistant)
    assert 'LucideThumbsDown' in str(assistant)


def _rendered(component: rx.Component) -> str:
    """Плоский рендер: props и подписи одним текстом."""
    return json.dumps(component.render(), ensure_ascii=False, default=str)


def _button_props(wrapper: rx.Component) -> list[str]:
    """Props кнопки внутри тултипа: тултип — обёртка, контракт — у кнопки."""
    child = next(iter(wrapper.children))
    rendered: dict[str, Any] = child.render()
    return [str(prop) for prop in rendered.get('props', [])]


def _prop(props: list[str], prefix: str) -> str:
    for prop in props:
        if prop.startswith(prefix):
            return prop
    raise AssertionError(f'нет свойства {prefix!r} в {props}')


def test_answer_actions_share_size_tooltip_and_accessible_name() -> None:
    """Копия и обе оценки — один размер, тултип и `aria-label` у каждого действия.

    Размер пресс-таргета задан точками останова, а не действием: 44 px до `md`
    и 32 px на широком экране, иначе ряд из трёх иконок не влезал на 390 px.
    """
    # Arrange: три действия под одним ответом.
    actions = {
        'copy': _copy_button(),
        'up': _feedback_button({'run_id': 'run-1', 'rating': '0'}, value='1', icon='thumbs-up', label='Полезно'),
        'down': _feedback_button(
            {'run_id': 'run-1', 'rating': '0'}, value='-1', icon='thumbs-down', label='Не полезно'
        ),
    }

    # Act: снять props кнопки и тултипа для каждого действия.
    rendered = {
        name: (_button_props(wrapper), [str(prop) for prop in wrapper.render().get('props', [])])
        for name, wrapper in actions.items()
    }

    # Assert: имя, подсказка и общий таргет у всех; состояние — только у оценки.
    for name, (props, tooltip) in rendered.items():
        css = _prop(props, 'css:')
        accessible_name = _prop(props, '"aria-label":')
        has_tooltip = any(prop.startswith('content:') for prop in tooltip)
        sized_by_breakpoint = '"44px"' in css and '"32px"' in css

        assert accessible_name, f'{name}: кнопка без доступного имени'
        assert has_tooltip, f'{name}: нет тултипа'
        assert sized_by_breakpoint, f'{name}: размер таргета не по точкам останова'

    assert not any(prop.startswith('"aria-pressed"') for prop in rendered['copy'][0])
    for name in ('up', 'down'):
        assert any(prop.startswith('"aria-pressed"') for prop in rendered[name][0])


def test_answer_actions_stay_on_one_line() -> None:
    """Ряд действий не переносится: на узком экране три иконки остаются строкой."""
    # Arrange: ответ ассистента с сохранённым запуском и нейтральной оценкой.
    message = {'role': 'assistant', 'text': 'Ответ', 'caveat': '', 'run_id': 'run-1', 'rating': '0'}

    # Act: отрисовать пузырь целиком.
    rendered = _rendered(_message_bubble(message))

    # Assert: оба уровня ряда (действия и оценки) запрещают перенос.
    assert rendered.count('wrap:\\"nowrap\\"') == 2
