"""Чат поддержки: отдельное состояние, закреплённый агент и плавающее окно.

Поддержка не режим основного чата: у неё собственный диалог, поэтому открытие
виджета не сбрасывает основной разговор, а лента и черновик не дублируются.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from src.application.support.constants import SUPPORT_AGENT_ID
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.support_state import SupportChatState

if TYPE_CHECKING:
    import pytest


def _support() -> SupportChatState:
    """Свежий `SupportChatState` без Reflex-инициализации подсостояний."""
    return SupportChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах


def _chat() -> ChatState:
    """Свежий `ChatState` без Reflex-инициализации подсостояний."""
    return ChatState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах


async def test_start_support_opens_widget_with_pinned_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Виджет открывается на новом разговоре с закреплённым агентом поддержки."""
    # Arrange
    state = _support()
    state.status = 'idle'

    async def _principal(self: Any) -> None:
        return None

    monkeypatch.setattr(SupportChatState, '_principal', _principal)

    # Act
    await state.start_support()

    # Assert
    assert state.selected_agent_id == SUPPORT_AGENT_ID
    assert state.support_widget_open is True
    assert state._conversation_id == ''


async def test_start_support_leaves_main_chat_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    """Открытие поддержки не трогает основной разговор и черновик основного чата."""
    # Arrange
    chat = _chat()
    chat.draft = 'Что улучшить в плане?'
    chat._conversation_id = 'support-conv'
    chat.active_conversation = 'support-conv'
    chat.selected_agent_id = 'assistant'
    chat._messages = [{'role': 'user', 'text': 'вопрос', 'caveat': '', 'run_id': 'r1', 'rating': '0'}]
    support = _support()

    async def _principal(self: Any) -> None:
        return None

    monkeypatch.setattr(SupportChatState, '_principal', _principal)

    # Act
    await support.start_support()

    # Assert
    assert chat.draft == 'Что улучшить в плане?'
    assert chat._conversation_id == 'support-conv'
    assert chat.active_conversation == 'support-conv'
    assert chat.selected_agent_id == 'assistant'
    assert chat._messages


async def test_start_support_loads_model_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """Каталог моделей нужен селектору «Параметры» в композере виджета."""
    # Arrange
    state = _support()
    calls: list[str] = []

    async def _principal(self: Any) -> str:
        return 'usr_1'

    async def _load(view: Any, container: Any, *, user_id: str, locale: str = 'ru') -> None:
        del view, container, locale
        calls.append(user_id)

    monkeypatch.setattr(SupportChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.support_state.chat_models.load_model_options', _load)
    monkeypatch.setattr('src.ui_reflex.chat.support_state.get_app_container', object)

    # Act
    await state.start_support()

    # Assert
    assert calls == ['usr_1']


def test_close_support_widget_keeps_conversation() -> None:
    """Закрытие панели не удаляет разговор поддержки."""
    state = _support()
    state.support_widget_open = True
    state._conversation_id = 'conv-support'

    state.close_support_widget()

    assert state.support_widget_open is False
    assert state._conversation_id == 'conv-support'


async def test_start_support_reopens_existing_support_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторный клик возвращает закрытую панель, не начиная новый разговор."""
    # Arrange
    state = _support()
    state._conversation_id = 'conv-support'
    state.support_widget_open = False
    state.status = 'running'
    state._run_id = 'r1'

    async def _principal(self: Any) -> None:
        raise AssertionError('повторный вход не должен читать каталог или сессию')

    monkeypatch.setattr(SupportChatState, '_principal', _principal)

    # Act
    await state.start_support()

    # Assert
    assert state.support_widget_open is True
    assert state._conversation_id == 'conv-support'


async def test_support_busy_does_not_start_new_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Занятый support-запуск не переключает поддержку на новый разговор."""
    # Arrange
    state = _support()
    state.status = 'running'

    async def _principal(self: Any) -> str:
        return 'usr_1'

    monkeypatch.setattr(SupportChatState, '_principal', _principal)

    # Act
    await state.start_support()

    # Assert
    assert state.support_widget_open is False
    assert state.selected_agent_id == ''
    assert state.notice != ''


async def test_support_widget_moves_focus(monkeypatch: pytest.MonkeyPatch) -> None:
    """Открытие и закрытие переводят фокус: лаунчер при открытии исчезает из DOM."""
    # Arrange
    state = _support()

    async def _principal(self: Any) -> None:
        return None

    monkeypatch.setattr(SupportChatState, '_principal', _principal)

    # Act
    opened = await state.start_support()
    closed = state.close_support_widget()

    # Assert
    assert opened is not None
    assert 'data-support-close' in str(opened.args)
    assert closed is not None
    assert 'data-support-launcher' in str(closed.args)


def test_turn_modes_carries_agent_and_model() -> None:
    """Агент, reasoning и выбранная модель уходят в `modes` по своим правилам."""
    state = _support()
    state.selected_agent_id = SUPPORT_AGENT_ID

    assert state._turn_modes() == {'agent': SUPPORT_AGENT_ID, 'reasoning': 'auto'}

    state.selected_model = 'ollama:qwen3'
    state.selected_reasoning = 'low'
    # Уровень уходит только если его объявила выбранная модель; иначе
    # неизвестная возможность не превращается в обещание поддержки.
    assert state._turn_modes()['reasoning'] == 'auto'

    state.model_options = [
        {
            'id': 'ollama:qwen3',
            'label': 'Ollama · qwen3',
            'reasoning_supported': True,
            'reasoning_levels': ['low', 'high'],
        }
    ]
    assert state._turn_modes() == {
        'agent': SUPPORT_AGENT_ID,
        'model': 'ollama:qwen3',
        'reasoning': 'low',
    }


def test_turn_modes_keeps_reasoning_without_selected_model() -> None:
    """Выбранный reasoning уходит в `modes` даже при пустой модели."""
    state = _support()
    state.selected_reasoning = 'low'

    assert state._turn_modes()['reasoning'] == 'low'


def test_main_chat_has_no_support_mode() -> None:
    """Поддержка больше не режим основного чата: отдельное состояние и событие."""
    assert 'support_mode' not in ChatState.vars
    assert 'start_support' not in ChatState.event_handlers
    assert 'start_support' in SupportChatState.event_handlers
    assert 'close_support_widget' in SupportChatState.event_handlers


def test_support_widget_binds_support_state() -> None:
    """Виджет и лаунчер привязаны к состоянию поддержки, а не к основному чату."""
    from src.ui_reflex.chat.components import support_launcher, support_widget  # noqa: PLC0415 - тяжёлый UI-импорт

    widget = str(support_widget().render())
    launcher = str(support_launcher().render())

    assert 'support_chat_state' in widget
    assert 'support_chat_state' in launcher
    assert 'chat_state' not in widget.replace('support_chat_state', '')
    assert 'chat_state' not in launcher.replace('support_chat_state', '')


def test_main_chat_and_support_widget_mark_their_surfaces() -> None:
    """Две одновременно смонтированные поверхности различимы по `data-chat-surface`."""
    from src.ui_reflex.chat.components import chat_view, support_widget  # noqa: PLC0415 - тяжёлый UI-импорт
    from src.ui_reflex.workspace.components.today import _today_content  # noqa: PLC0415 - тяжёлый UI-импорт

    panel = str(chat_view().render())
    widget = str(support_widget().render())
    today = str(_today_content().render())

    assert '"data-chat-surface":"main"' in panel
    assert '"data-chat-panel":"true"' in panel
    assert '"data-chat-surface":"support"' in widget
    assert '"data-support-widget":"true"' in widget
    assert '"data-chat-surface":"main"' in today


def test_support_launcher_shows_only_from_lg() -> None:
    """Лаунчер поддержки не виден ниже `lg` и не перекрывает композер на 1024."""
    from src.ui_reflex.chat.components import support_launcher  # noqa: PLC0415 - тяжёлый UI-импорт

    rendered = str(support_launcher().render())

    assert '@media screen and (min-width: 80em)' in rendered
    assert '@media screen and (min-width: 62em)' not in rendered
