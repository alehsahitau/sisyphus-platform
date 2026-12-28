"""Общие блоки продукта: строка разговора, реплика и примитивы действий.

Блоки обязаны собираться без запущенного состояния: данные и обработчики
приходят параметрами, а `ChatState`/`WorkspaceState` остаются в адаптерах
разделов. Тесты фиксируют эту границу и контракт `data-*`, на который
опираются e2e.
"""

from __future__ import annotations

from pathlib import Path

import reflex as rx

from src.ui_reflex.blocks.chat import message_bubble
from src.ui_reflex.blocks.conversations import conversation_row
from src.ui_reflex.design.buttons import icon_link
from src.ui_reflex.design.layout import COMPONENTS
from src.ui_reflex.design.tiles import icon_tile

_ROOT = Path(__file__).resolve().parents[3]

#: Строка разговора: минимальный набор полей проекции.
_CONVERSATION: dict[str, str] = {
    'conversation_id': 'c1',
    'title': 'Разбор задачи',
    'updated_at': '',
    'updated_at_iso': '',
}


def _markup(component: rx.Component) -> str:
    """Плоское дерево компонента: подписи, `Var`-выражения и props."""
    chunks: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            chunks.append(node)
        else:
            expression = getattr(node, '_js_expr', None)
            chunks.append(str(expression) if expression is not None else str(node))

    walk(component.render())
    return '\n'.join(chunks)


def test_blocks_do_not_import_domain_states() -> None:
    """Блок не знает о состояниях экранов: иначе его нельзя переиспользовать."""
    offenders: list[str] = []
    for path in sorted((_ROOT / 'src' / 'ui_reflex' / 'blocks').rglob('*.py')):
        source = path.read_text(encoding='utf-8')
        for name in ('chat.state', 'workspace.state', 'AppContainer', 'bootstrap'):
            if name in source:
                offenders.append(f'{path.name}: {name}')

    assert offenders == [], offenders


def test_message_bubble_renders_without_chat_state() -> None:
    """Реплика рисуется из данных строки: оценки и busy передаёт адаптер чата."""
    # Act: read-only вариант — только копия ответа.
    rendered = _markup(message_bubble({'role': 'assistant', 'text': 'ответ'}))

    # Assert: нет ни флага запуска, ни оценки, но копия на месте.
    assert 'is_busy' not in rendered
    assert 'data-feedback' not in rendered
    assert 'data-answer-action' in rendered
    assert 'data-message-text' in rendered


def test_message_bubble_markdown_disables_raw_html() -> None:
    """Ответ ассистента — markdown без rehypeRaw: HTML из текста не исполняется."""
    # Act
    rendered = _markup(message_bubble({'role': 'assistant', 'text': '<script>alert(1)</script>'}))

    # Assert
    assert 'ReactMarkdown' in rendered
    assert 'rehypeRaw' not in rendered


def test_message_bubble_appends_passed_feedback_row() -> None:
    """Переданный ряд оценок становится действием ответа и не меняет разметку."""
    # Arrange
    feedback = rx.button('оценить', custom_attrs={'data-feedback': 'up'})

    # Act
    rendered = _markup(message_bubble({'role': 'assistant', 'text': 'ответ'}, feedback=feedback))

    # Assert
    assert 'data-feedback' in rendered
    assert 'data-answer-action' in rendered


def test_message_bubble_renders_user_actions_only_inside_user_replica() -> None:
    """Действие пользователя показывается у его реплики и скрыто у ответа/read-only."""
    # Arrange
    action = rx.button('Переписать', custom_attrs={'data-answer-action': 'rewrite'})

    # Act
    user = _markup(message_bubble({'role': 'user', 'text': 'вопрос'}, user_actions=action))
    assistant = _markup(message_bubble({'role': 'assistant', 'text': 'ответ'}, user_actions=action))
    readonly = _markup(message_bubble({'role': 'user', 'text': 'вопрос'}))

    # Assert
    assert '"data-answer-action":"rewrite"' in user
    assert 'rewrite' not in assistant
    assert 'rewrite' not in readonly


def test_conversation_row_keeps_each_screen_contract() -> None:
    """Сайдбар чата и «История» делят разметку, но сохраняют свои `data-*`."""
    # Act
    sidebar = _markup(
        conversation_row(
            _CONVERSATION,
            locale_var='ru',
            on_delete=None,
            variant='sidebar',
            active=False,
        )
    )
    history = _markup(conversation_row(_CONVERSATION, locale_var='ru', on_delete=None, variant='history'))

    # Assert: ссылка сайдбара и ссылка истории различимы для e2e и JS.
    assert '"data-conversation":"c1"' in sidebar
    assert '"data-action":"open-conversation"' not in sidebar
    assert '"data-action":"open-conversation"' in history
    assert '"data-conversation":"c1"' not in history
    # Удаление с подтверждением есть в обоих вариантах.
    for rendered in (sidebar, history):
        assert 'data-conversation-delete' in rendered
        assert 'data-conversation-delete-confirm' in rendered


def test_icon_link_is_one_anchor_with_accessible_name() -> None:
    """Иконочная ссылка — один `<a>` с `aria-label`, подсказкой и `data-action`."""
    markup = _markup(
        icon_link(
            'arrow-up-right',
            href='/chat/c1',
            label_key='workspace.history.open',
            data_action='open-run-chat',
        )
    )

    assert 'aria-label' in markup
    assert '"data-action":"open-run-chat"' in markup
    assert 'to:"/chat/c1"' in markup


def test_icon_tile_takes_size_from_config() -> None:
    """Плитка-иконка читает сторону из `[components]`, а не из литерала."""
    rendered = _markup(icon_tile('brain'))

    assert COMPONENTS.icon_tile in rendered
    assert '48px' in _markup(icon_tile('brain', size='48px'))
