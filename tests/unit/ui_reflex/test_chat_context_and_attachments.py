# ty: ignore[unknown-argument]
"""Контракты UI для безопасных текстовых вложений чата и нейтрального контекста цели.

Проверяем:
- загрузку файлов с превью/предупреждением, явной отправкой и защитой сессии;
- multi-turn отправку с разными файлами без утечки между ходами;
- сохранение busy/queue, fork, retry и изоляцию Support Chat;
- 1:1 паритет новых ключей i18n `[catalogs.{ru,en}.chat.attachments]`.
"""

from __future__ import annotations

import tomllib
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from reflex.istate.data import PageData

from src.application.chat_attachments import compose_prompt_with_attachments
from src.application.conversations.dto import MessageRecord, SharedConversationPage
from src.application.errors import NotFoundError
from src.application.events import RunStatus
from src.bootstrap.chat_attachments import get_chat_attachment_service
from src.infrastructure.config.features import FeatureState
from src.ui_reflex.blocks.chat import message_bubble
from src.ui_reflex.chat import composer_actions as chat_composer_actions
from src.ui_reflex.chat.attachments_ui import attachment_trigger
from src.ui_reflex.chat.composer import composer_card
from src.ui_reflex.chat.composer_guards import retry_block_reason
from src.ui_reflex.chat.history_rows import history_message_row
from src.ui_reflex.chat.rewrite import eligible_rewrite_run_id
from src.ui_reflex.chat.share_state import SharedChatState
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.chat.support_state import SupportChatState
from src.ui_reflex.chat.watcher import CONNECTED

if TYPE_CHECKING:
    import pytest

_ROOT = Path(__file__).resolve().parents[3]


class _FakeUpload:
    """Минимальный заменитель `rx.UploadFile` для юнит-тестов."""

    def __init__(self, name: str, data: bytes, content_type: str = '') -> None:
        self.name = name
        self.filename = name
        self.content_type = content_type
        self._data = data

    async def read(self, size: int = -1) -> bytes:
        return self._data if size < 0 else self._data[:size]


def _uploads(*items: _FakeUpload) -> Any:
    return list(items)


def _chat() -> ChatState:
    state = ChatState(_reflex_internal_init=True, init_substates=False)
    state.locale = 'ru'
    return state


def _make_accept_container(
    captured: list[Any],
    *,
    error: Exception | None = None,
) -> SimpleNamespace:
    async def _ensure_runtime_ready(**_kwargs: Any) -> None:
        return None

    async def _runtime_status() -> SimpleNamespace:
        return SimpleNamespace(execution_mode='worker', fallback_reason='')

    async def _execute_turn(command: Any) -> SimpleNamespace:
        captured.append(command)
        if error is not None:
            raise error
        return SimpleNamespace(run_id=f'run_{len(captured)}')

    async def _noop(*_args: Any, **_kwargs: Any) -> None:
        return None

    return SimpleNamespace(
        ensure_runtime_ready=_ensure_runtime_ready,
        get_runtime_status_query=SimpleNamespace(execute=_runtime_status),
        accept_turn_use_case=SimpleNamespace(execute=_execute_turn),
        list_conversations_query=SimpleNamespace(execute=_noop),
        chat_attachment_service=get_chat_attachment_service(),
    )


def _patch_auth_and_container(
    monkeypatch: pytest.MonkeyPatch,
    *,
    user_id: str | None,
    container: Any,
) -> None:
    async def _principal(self: Any) -> str | None:
        del self
        return user_id

    async def _principal_role(self: Any) -> str:
        del self
        return 'user'

    async def _after_turn(self: Any, *_args: Any, **_kwargs: Any) -> None:
        del self

    async def _ensure_principal(state: Any) -> str | None:
        del state
        return user_id

    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr(ChatState, '_principal_role', _principal_role)
    monkeypatch.setattr(ChatState, '_after_turn_accepted', _after_turn)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.attachments_state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.workspace.support.ensure_principal', _ensure_principal)


async def test_upload_requires_authenticated_session_and_never_auto_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Без сессии загрузка отклоняется; с сессией создаёт превью и НЕ отправляет ход."""
    captured: list[Any] = []
    container = _make_accept_container(captured)

    # Без сессии сервис не вызывается.
    state_anon = _chat()
    _patch_auth_and_container(monkeypatch, user_id=None, container=container)
    service_called = False

    def _forbidden_service() -> Any:
        nonlocal service_called
        service_called = True
        raise AssertionError('service must not be called without auth')

    monkeypatch.setattr('src.ui_reflex.chat.attachments_state.get_app_container', _forbidden_service)
    await state_anon.upload_chat_attachments(_uploads(_FakeUpload('notes.txt', b'hello')))
    assert not service_called
    assert state_anon.chat_attachments == []
    assert state_anon.attachment_error != ''

    # С сессией файл извлекается в превью без автоотправки и без записи в память.
    state = _chat()
    monkeypatch.undo()
    _patch_auth_and_container(monkeypatch, user_id='usr_a', container=container)

    await state.upload_chat_attachments(_uploads(_FakeUpload('notes.txt', 'Заметки для разбора'.encode())))

    assert len(state.chat_attachments) == 1
    assert state.chat_attachments[0]['filename'] == 'notes.txt'
    assert 'Заметки для разбора' in state.chat_attachments[0]['preview']
    assert captured == []  # Загрузка никогда не отправляет сообщение сама.

    # Изображение честно отклоняется.
    await state.upload_chat_attachments(_uploads(_FakeUpload('shot.png', b'\x89PNGfake', 'image/png')))
    assert len(state.chat_attachments) == 1
    assert 'vision' in state.attachment_error.lower() or 'изображен' in state.attachment_error.lower()

    # Съёмность файла работает.
    att_id = state.chat_attachments[0]['id']
    state.remove_chat_attachment(att_id)
    assert state.chat_attachments == []


async def test_multi_turn_file_handling_isolated_across_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Многоходовой сценарий: каждый ход получает ровно свои вложения без утечки."""
    captured: list[Any] = []
    container = _make_accept_container(captured)
    state = _chat()
    _patch_auth_and_container(monkeypatch, user_id='usr_a', container=container)

    # Ход 1: notes.txt + хук `_transform_outgoing_prompt` (как `/compact`).
    await state.upload_chat_attachments(_uploads(_FakeUpload('notes.txt', 'Данные первого хода'.encode())))
    monkeypatch.setattr(ChatState, '_transform_outgoing_prompt', lambda _self, text: f'/compact focus\n{text}')
    state.draft = 'Проверь заметки'
    events_1 = [event async for event in state.send({'prompt': 'Проверь заметки'})]

    assert events_1
    assert len(captured) == 1
    cmd1 = captured[0]
    assert cmd1.prompt.startswith('/compact focus\nПроверь заметки\n\n<attached_file ')
    assert 'Данные первого хода' in cmd1.prompt
    # После принятия хода черновик и файлы очищены, а строка ленты хранит чистый текст и метаданные.
    assert state.chat_attachments == []
    user_row_1 = next(row for row in state._messages if row.get('role') == 'user' and row.get('run_id') == 'run_1')
    assert '<attached_file' not in str(user_row_1['text'])
    assert user_row_1['attached_files'] == [{'filename': 'notes.txt', 'format': 'txt', 'truncated': '0'}]

    # Завершаем ход 1 и отправляем ход 2 с CSV.
    state.status = RunStatus.COMPLETED.value
    state._run_id = ''
    monkeypatch.setattr(ChatState, '_transform_outgoing_prompt', lambda _self, text: text)
    await state.upload_chat_attachments(_uploads(_FakeUpload('metrics.csv', b'metric,value\nlatency,12ms')))
    state.draft = 'Сравни метрики'
    _ = [event async for event in state.send({'prompt': 'Сравни метрики'})]

    assert len(captured) == 2
    cmd2 = captured[1]
    assert 'latency | 12ms' in cmd2.prompt
    assert 'Данные первого хода' not in cmd2.prompt
    assert state.chat_attachments == []

    # Ход 3: обычный текст без файлов.
    state.status = RunStatus.COMPLETED.value
    state._run_id = ''
    state.draft = 'Обычный вопрос'
    _ = [event async for event in state.send({'prompt': 'Обычный вопрос'})]

    assert len(captured) == 3
    cmd3 = captured[2]
    assert cmd3.prompt == 'Обычный вопрос'
    assert '<attached_file' not in cmd3.prompt


async def test_server_refusal_keeps_draft_and_attachments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Отказ сервера при приёме хода сохраняет черновик и вложения."""
    captured: list[Any] = []
    container = _make_accept_container(captured, error=NotFoundError('Turn rejected'))
    state = _chat()
    _patch_auth_and_container(monkeypatch, user_id='usr_b', container=container)

    await state.upload_chat_attachments(_uploads(_FakeUpload('note.txt', b'keep me')))
    state.draft = 'Посмотри'

    events = [event async for event in state.send({'prompt': 'Посмотри'})]

    assert events == []
    assert len(captured) == 1
    assert state.notice_kind == 'error'
    assert state.chat_attachments  # Файлы сохранены.
    assert state.draft == 'Посмотри'


async def test_busy_fork_and_retry_block_when_attachments_present(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Очередь при busy, fork и retry не теряют вложения и не подменяют черновик."""
    captured: list[Any] = []
    container = _make_accept_container(captured)
    state = _chat()
    _patch_auth_and_container(monkeypatch, user_id='usr_a', container=container)
    enqueued: list[str] = []

    async def _fake_enqueue(self: Any, prompt: str, user_id: str) -> None:
        del self, user_id
        enqueued.append(prompt)

    monkeypatch.setattr(ChatState, '_enqueue_message', _fake_enqueue)

    # 1) Busy + attachment -> заблокировано, в очередь НЕ уходит.
    state.status = RunStatus.RUNNING.value
    state._run_id = 'run_active'
    state.draft = 'Уточнение'
    await state.upload_chat_attachments(_uploads(_FakeUpload('a.txt', b'abc')))
    assert state.context_send_blocked is True
    assert state.can_submit_draft is False
    _ = [event async for event in state.send({'prompt': 'Уточнение'})]
    assert enqueued == []
    assert captured == []

    # После снятия вложений обычная очередь работает штатно.
    state.clear_chat_attachments()
    assert state.context_send_blocked is False
    assert state.can_submit_draft is True
    _ = [event async for event in state.send({'prompt': 'Уточнение'})]
    assert enqueued == ['Уточнение']

    # 2) Fork + file attachment -> заблокировано.
    state.status = RunStatus.COMPLETED.value
    state._run_id = ''
    state.has_fork_draft = True
    await state.upload_chat_attachments(_uploads(_FakeUpload('b.txt', b'abc')))
    assert state.context_send_blocked is True
    _ = [event async for event in state.send({'prompt': 'Ветка'})]
    assert captured == []

    # 3) Retry не подставляет текущие черновые файлы в повторяемый ход.
    state.has_fork_draft = False
    state._messages = [{'role': 'user', 'run_id': 'r-old', 'text': 'Старый вопрос'}]
    _ = [event async for event in state.retry_turn('r-old')]
    assert captured == []
    assert state.notice != ''

    # Ход, у которого были собственные вложения, тоже блокируется от подмены.
    state.clear_chat_attachments()
    state._messages = [
        {
            'role': 'user',
            'run_id': 'r-file',
            'text': 'С файлом',
            'attached_files': [{'filename': 'notes.txt', 'format': 'txt', 'truncated': '0'}],
        }
    ]
    _ = [event async for event in state.retry_turn('r-file')]
    assert captured == []
    assert retry_block_reason(state, state._messages[0]) == 'chat.attachments.retry_blocked'


def test_support_surface_preserves_isolation() -> None:
    """Основной чат умеет контекст и вложения; Support Chat полностью изолирован."""
    assert ChatState.supports_composer_context() is True
    assert ChatState.supports_file_attachments() is True

    assert SupportChatState.supports_composer_context() is False
    assert SupportChatState.supports_file_attachments() is False
    support_markup = str(composer_card(dock=True, state=SupportChatState, compact=True, show_context=False).render())
    assert 'data-attachment-dropzone' not in support_markup
    assert 'data-composer-context' not in support_markup


def test_i18n_attachments_namespace_parity() -> None:
    """Новый раздел `[catalogs.{ru,en}.chat.attachments]` симметричен в RU и EN."""
    ru = tomllib.loads((_ROOT / 'config' / 'i18n' / 'ru.toml').read_text(encoding='utf-8'))
    en = tomllib.loads((_ROOT / 'config' / 'i18n' / 'en.toml').read_text(encoding='utf-8'))

    ru_keys = set(ru['catalogs']['ru']['chat']['attachments'].keys())
    en_keys = set(en['catalogs']['en']['chat']['attachments'].keys())

    assert ru_keys
    assert ru_keys == en_keys


def test_computed_send_block_vars_declare_explicit_reflex_deps() -> None:
    """`context_send_blocked` и `context_send_hint` объявляют зависимости для кэша Reflex."""
    blocked_deps = set().union(*ChatState.computed_vars['context_send_blocked']._deps(ChatState).values())
    hint_deps = set().union(*ChatState.computed_vars['context_send_hint']._deps(ChatState).values())

    assert {'chat_attachments', 'has_fork_draft', 'status'} <= blocked_deps
    assert {'chat_attachments', 'has_fork_draft', 'status', 'locale'} <= hint_deps


def test_rewrite_blocks_turns_with_attachments() -> None:
    """В основном чате rewrite недоступен для хода с файловыми вложениями."""
    state = _chat()
    state._conversation_id = 'conv-1'
    state.status = RunStatus.COMPLETED.value
    state.connection_status = CONNECTED
    state._messages = [
        {'role': 'user', 'run_id': 'run-plain', 'text': 'Обычный ход'},
    ]
    assert eligible_rewrite_run_id(state) == 'run-plain'

    state._messages = [
        {
            'role': 'user',
            'run_id': 'run-file',
            'text': 'С файлом',
            'attached_files': [{'filename': 'notes.txt', 'format': 'txt', 'truncated': '0'}],
        },
    ]
    assert eligible_rewrite_run_id(state) == ''


def test_history_rows_and_message_bubble_hide_raw_attached_file_xml() -> None:
    """История и пузырь пользователя показывают чип файла вместо сырого `<attached_file>` XML."""
    stored = compose_prompt_with_attachments(
        'Проверь заметки',
        [{'filename': 'notes.txt', 'extension': 'txt', 'text': 'Секретный текст', 'truncated': False}],
    )
    record: Any = SimpleNamespace(
        role='user',
        content=stored,
        caveat='',
        run_id='run-h1',
        metadata={},
        citations=(),
    )

    row = history_message_row(record)
    assert row['text'] == 'Проверь заметки'
    assert '<attached_file' not in row['text']
    assert row['attached_files'] == [{'filename': 'notes.txt', 'format': 'txt', 'truncated': '0'}]

    rendered = str(message_bubble(row).render())
    assert 'data-attached-file-chip' in rendered
    assert 'notes.txt' in rendered
    assert '<attached_file' not in rendered


def test_attachment_trigger_honors_tri_state_feature_flag_and_drop_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`attachment_trigger` уважает `OFF`/`SOON`/`ON`, а `on_drop_rejected` локализован."""
    monkeypatch.setattr(
        chat_composer_actions,
        'FEATURES',
        SimpleNamespace(composer_attach=FeatureState.OFF, composer_mic=FeatureState.ON),
    )
    assert 'data-attachment-trigger' not in str(attachment_trigger(state=ChatState).render())

    monkeypatch.setattr(
        chat_composer_actions,
        'FEATURES',
        SimpleNamespace(composer_attach=FeatureState.SOON, composer_mic=FeatureState.ON),
    )
    soon_markup = str(attachment_trigger(state=ChatState).render())
    assert 'aria-disabled' in soon_markup
    assert 'data-attachment-dropzone' not in soon_markup

    monkeypatch.setattr(
        chat_composer_actions,
        'FEATURES',
        SimpleNamespace(composer_attach=FeatureState.ON, composer_mic=FeatureState.ON),
    )
    on_tree = attachment_trigger(state=ChatState)
    on_markup = str(on_tree.render())
    assert 'data-attachment-trigger' in on_markup
    assert 'data-attachment-dropzone' in on_markup
    hooks_js = '\n'.join(str(h) for h in on_tree._get_all_hooks())
    assert 'upload_chat_attachments' in hooks_js
    assert 'handle_chat_attachment_rejected' in hooks_js
    assert '1500000' in hooks_js

    state = _chat()
    state.handle_chat_attachment_rejected([{'errors': [{'code': 'file-too-large'}]}])
    assert '1,5 МБ' in state.attachment_error


async def test_shared_chat_state_strips_attachment_xml_and_hides_body_on_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`SharedChatState` не передаёт на клиент `<attached_file>` и тело файла."""
    composed = compose_prompt_with_attachments(
        'Покажи ключевые риски',
        [{'filename': 'brief.md', 'extension': 'md', 'text': 'PRIVATE_ATTACHMENT_TEXT', 'truncated': False}],
    )

    class _StubShareQuery:
        async def execute(self, **_: Any) -> SharedConversationPage:
            return SharedConversationPage(
                conversation_id='conv-share',
                title='Обсуждение',
                messages=(
                    MessageRecord(
                        conversation_id='conv-share',
                        message_id='m-1',
                        run_id='r-1',
                        role='user',
                        content=composed,
                    ),
                    MessageRecord(
                        conversation_id='conv-share',
                        message_id='m-2',
                        run_id='r-1',
                        role='assistant',
                        content='Риски перечислены.',
                    ),
                ),
                shared_at=datetime(2026, 12, 29, 0, 20, tzinfo=UTC),
            )

    async def _ready(**_: Any) -> None:
        return None

    async def _get_state(_self: Any, _cls: Any) -> Any:
        return SimpleNamespace(locale='ru')

    container = SimpleNamespace(
        ensure_runtime_ready=_ready,
        get_shared_conversation_query=_StubShareQuery(),
    )
    monkeypatch.setattr('src.ui_reflex.chat.share_state._sharing_enabled', lambda: True)
    monkeypatch.setattr('src.ui_reflex.chat.share_state.get_app_container', lambda: container)
    monkeypatch.setattr(SharedChatState, 'get_state', _get_state)

    state = SharedChatState(_reflex_internal_init=True, init_substates=False)
    state.rx_router_page = PageData(params={'token': 'tok-share'})
    await state.on_load_share()

    assert len(state.messages) == 2
    user_row, assistant_row = state.messages
    assert user_row['text'] == 'Покажи ключевые риски'
    assert '<attached_file' not in str(user_row)
    assert 'PRIVATE_ATTACHMENT_TEXT' not in str(user_row)
    assert user_row['attached_files'] == [{'filename': 'brief.md', 'format': 'md', 'truncated': '0'}]
    assert assistant_row == {'role': 'assistant', 'text': 'Риски перечислены.', 'caveat': ''}
