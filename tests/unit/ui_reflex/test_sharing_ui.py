# ty: ignore[unknown-argument]
"""UI-состояние просмотра по ссылке и создание ссылки владельцем."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
import reflex as rx
from reflex.istate.data import PageData, ReflexURL, URLData
from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines

from src.application.conversations.dto import (
    ConversationRecord,
    ConversationShareRecord,
    MessageRecord,
    SharedConversationPage,
)
from src.application.errors import NotFoundError
from src.infrastructure.logging import clear_log_context
from src.ui_reflex.chat.share_components import shared_page
from src.ui_reflex.chat.share_state import SharedChatState
from src.ui_reflex.chat.state import ChatState

_USER = 'usr_owner'
_NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
_RAW_TOKEN = 'raw-token-value'  # noqa: S105 - тестовый токен


def _page() -> SharedConversationPage:
    conversation = ConversationRecord(
        conversation_id='conv-1',
        user_id=_USER,
        thread_id='conv-1',
        title='Разбор задачи',
        created_at=_NOW,
        updated_at=_NOW,
    )
    return SharedConversationPage(
        conversation_id=conversation.conversation_id,
        title=conversation.title,
        messages=(
            MessageRecord(
                conversation_id='conv-1',
                message_id='m1',
                run_id='r1',
                role='user',
                content='Разбери задачу',
            ),
            MessageRecord(
                conversation_id='conv-1',
                message_id='m2',
                run_id='r1',
                role='assistant',
                content='Готово',
                caveat='проверка не выполнена',
            ),
        ),
        shared_at=_NOW,
    )


class _Query:
    """Запрос, возвращающий заранее заданное значение или поднимающий ошибку."""

    def __init__(self, value: Any = None, *, error: Exception | None = None) -> None:
        self._value = value
        self._error = error

    async def execute(self, **_: Any) -> Any:
        if self._error is not None:
            raise self._error
        return self._value


def _shared(*, token: str = _RAW_TOKEN) -> SharedChatState:
    state = SharedChatState(_reflex_internal_init=True, init_substates=False)
    state.rx_router_page = PageData(params={'token': token})
    return state


def _principal(user_id: str | None) -> Any:
    async def _ensure_valid() -> str | None:
        return user_id

    return SimpleNamespace(ensure_valid=_ensure_valid)


@pytest.fixture
def _enable_sharing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr('src.ui_reflex.chat.share_state._sharing_enabled', lambda: True)


@pytest.fixture
def _login(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get_state(_self: Any, _cls: Any) -> Any:
        return _principal(_USER)

    monkeypatch.setattr(SharedChatState, 'get_state', _get_state)


@pytest.mark.usefixtures('_enable_sharing', '_login')
async def test_shared_state_loads_frozen_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """Страница по ссылке показывает заголовок, срез и оговорку."""
    container = SimpleNamespace(
        ensure_runtime_ready=lambda **_: _none(),
        get_shared_conversation_query=_Query(_page()),
    )
    monkeypatch.setattr('src.ui_reflex.chat.share_state.get_app_container', lambda: container)
    state = _shared()

    await state.on_load_share()

    assert state.loaded is True
    assert state.notice == ''
    assert state.conversation_title == 'Разбор задачи'
    assert [item['text'] for item in state.messages] == ['Разбери задачу', 'Готово']
    assert state.messages[1]['caveat'] == 'проверка не выполнена'
    assert state.shared_at_label == '02.11 12:00'
    assert state.shared_at_iso == _NOW.isoformat()
    assert state.has_messages is True


@pytest.mark.usefixtures('_enable_sharing', '_login')
async def test_shared_state_denies_unknown_link(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отозванная или неизвестная ссылка даёт единый отказ."""
    container = SimpleNamespace(
        ensure_runtime_ready=lambda **_: _none(),
        get_shared_conversation_query=_Query(error=NotFoundError('Ссылка недоступна.')),
    )
    monkeypatch.setattr('src.ui_reflex.chat.share_state.get_app_container', lambda: container)
    state = _shared()

    await state.on_load_share()

    assert state.has_error is True
    assert state.notice == 'Ссылка недоступна.'
    assert state.loaded is True


@pytest.mark.usefixtures('_enable_sharing', '_login')
async def test_shared_state_logs_rejection_code_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ ссылки виден эксплуатации по коду; сам токен в лог не попадает."""
    # Arrange: сервер отвечает единым отказом по ссылке.
    clear_log_context()
    buf, _ = _capture_json_logs()
    container = SimpleNamespace(
        ensure_runtime_ready=lambda **_: _none(),
        get_shared_conversation_query=_Query(error=NotFoundError('Ссылка недоступна.')),
    )
    monkeypatch.setattr('src.ui_reflex.chat.share_state.get_app_container', lambda: container)
    state = _shared()

    # Act: загрузка среза по ссылке.
    await state.on_load_share()

    # Assert: отказ зафиксирован кодом, токена в записи нет.
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'reflex: ссылка отклонена']
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert records[0]['code'] == 'not_found'
    assert _RAW_TOKEN not in str(records[0])


@pytest.mark.usefixtures('_enable_sharing')
async def test_shared_state_loads_without_login(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ссылка — capability: неавторизованный получатель видит срез и остаётся на RU."""
    container = SimpleNamespace(
        ensure_runtime_ready=lambda **_: _none(),
        get_shared_conversation_query=_Query(_page()),
    )
    monkeypatch.setattr('src.ui_reflex.chat.share_state.get_app_container', lambda: container)
    state = _shared()

    await state.on_load_share()

    assert state.has_error is False
    assert state.notice == ''
    assert state.conversation_title == 'Разбор задачи'
    assert [item['text'] for item in state.messages] == ['Разбери задачу', 'Готово']


@pytest.mark.usefixtures('_enable_sharing')
async def test_shared_state_syncs_locale_from_authenticated_principal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """EN-сессия получает английские подписи и дату, а не смешанный RU-интерфейс."""
    container = SimpleNamespace(
        ensure_runtime_ready=lambda **_: _none(),
        get_shared_conversation_query=_Query(_page()),
    )
    monkeypatch.setattr('src.ui_reflex.chat.share_state.get_app_container', lambda: container)

    async def _get_state(_self: Any, _cls: Any) -> Any:
        return SimpleNamespace(locale='en')

    monkeypatch.setattr(SharedChatState, 'get_state', _get_state)
    state = _shared()

    await state.on_load_share()

    assert state.locale == 'en'
    assert state.shared_at_label == 'Nov 2, 12:00'
    assert state.shared_at_iso == _NOW.isoformat()
    assert state.notice == ''


async def test_shared_state_honours_disabled_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Выключенный шаринг закрывает и уже созданные ссылки."""
    monkeypatch.setattr('src.ui_reflex.chat.share_state._sharing_enabled', lambda: False)
    state = _shared()

    await state.on_load_share()

    assert state.has_error is True
    assert state.notice == 'Просмотр по ссылке выключен в настройках.'


def test_shared_page_is_read_only() -> None:
    """Компонент страницы не содержит композера и кнопки отправки."""
    rendered = str(shared_page())

    assert isinstance(shared_page(), rx.Component)
    assert 'Сообщение агенту' not in rendered
    assert 'Send' not in rendered
    assert 'data-chat-input' not in rendered
    assert 'data-locale' in rendered
    assert 'SharedChatState' in rendered or 'shared_chat_state' in rendered
    assert 'shared_at_iso' in rendered


async def test_chat_creates_share_link_with_absolute_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """Владелец получает абсолютный URL и уведомление о заморозке."""
    state = ChatState(_reflex_internal_init=True, init_substates=False)
    state.share_enabled = True
    state.active_conversation = 'conv-1'
    state._conversation_id = 'conv-1'
    state.rx_router_url = URLData.from_url(ReflexURL('http://localhost:8913/chat/conv-1'))
    share = ConversationShareRecord(
        share_id='share-1',
        conversation_id='conv-1',
        owner_user_id=_USER,
        snapshot_seq=2,
        created_at=_NOW,
        expires_at=_NOW + timedelta(hours=24),
    )

    async def _principal(_: Any) -> str:
        return _USER

    async def _execute(**_: Any) -> tuple[ConversationShareRecord, str]:
        return share, 'token-abc'

    container = SimpleNamespace(
        create_conversation_share_use_case=SimpleNamespace(execute=_execute),
        list_conversation_shares_query=_Query((share,)),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    events = [event async for event in state.create_share_link()]

    assert state.share_url == 'http://localhost:8913/share/token-abc'
    assert state.has_share_link is True
    assert 'Ссылка создана' in state.share_notice
    assert 'Действует до' in state.share_notice
    assert state.has_share_links is True
    assert events


async def test_chat_share_requires_active_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Без выбранного разговора ссылка не создаётся."""
    state = ChatState(_reflex_internal_init=True, init_substates=False)
    state.share_enabled = True

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(ChatState, '_principal', _principal)

    events = [event async for event in state.create_share_link()]

    assert events == []
    assert state.share_notice == 'Сначала начните разговор.'
    assert state.share_url == ''


async def test_revoke_share_links_reports_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отзыв очищает показанную ссылку и сообщает число отозванных."""
    state = ChatState(_reflex_internal_init=True, init_substates=False)
    state._conversation_id = 'conv-1'
    state.share_url = 'http://localhost:8913/share/token-abc'

    async def _principal(_: Any) -> str:
        return _USER

    async def _execute(**_: Any) -> int:
        return 2

    container = SimpleNamespace(
        revoke_conversation_shares_use_case=SimpleNamespace(execute=_execute),
        list_conversation_shares_query=_Query(()),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    await state.revoke_share_links()

    assert state.share_url == ''
    assert state.share_notice == 'Отозвано ссылок: 2.'


async def _none() -> None:
    return None


@pytest.mark.usefixtures('_enable_sharing', '_login')
async def test_shared_state_reports_unexpected_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Неожиданный сбой адаптера не раскрывает детали и даёт честный notice."""
    container = SimpleNamespace(
        ensure_runtime_ready=lambda **_: _none(),
        get_shared_conversation_query=_Query(error=RuntimeError('boom')),
    )
    monkeypatch.setattr('src.ui_reflex.chat.share_state.get_app_container', lambda: container)
    state = _shared()

    await state.on_load_share()

    assert state.has_error is True
    assert state.notice == 'Не удалось открыть ссылку. Попробуйте позже.'


async def test_revoke_refuses_when_sharing_disabled() -> None:
    """Выключенный шаринг не даёт отзывать ссылки в обход настройки."""
    state = ChatState(_reflex_internal_init=True, init_substates=False)
    state.share_enabled = False

    await state.revoke_share_links()

    assert state.share_notice == 'Ссылки на разговор выключены в настройках.'


async def test_extend_share_link_updates_notice_and_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """Продление возвращает новое окно и обновляет панель ссылок."""
    state = ChatState(_reflex_internal_init=True, init_substates=False)
    state.share_enabled = True
    state._conversation_id = 'conv-1'
    extended = ConversationShareRecord(
        share_id='share-1',
        conversation_id='conv-1',
        owner_user_id=_USER,
        snapshot_seq=2,
        created_at=_NOW,
        # Срок считается от реального now в state: фиксированная _NOW делает
        # тест time-bomb'ом через двое суток после её даты.
        expires_at=datetime.now(tz=UTC) + timedelta(hours=48),
    )

    async def _principal(_: Any) -> str:
        return _USER

    async def _execute(**_: Any) -> ConversationShareRecord:
        return extended

    container = SimpleNamespace(
        extend_conversation_share_use_case=SimpleNamespace(execute=_execute),
        list_conversation_shares_query=_Query((extended,)),
    )
    monkeypatch.setattr(ChatState, '_principal', _principal)
    monkeypatch.setattr('src.ui_reflex.chat.state.get_app_container', lambda: container)
    monkeypatch.setattr('src.ui_reflex.chat.conversation.get_app_container', lambda: container)

    await state.extend_share_link('share-1')

    assert 'Ссылка продлена до' in state.share_notice
    assert state.share_links[0]['share_id'] == 'share-1'
    assert state.share_links[0]['status'] == 'active'
