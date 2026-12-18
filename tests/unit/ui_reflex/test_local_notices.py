# mypy: disable-error-code="call-arg,operator"
"""Локальные сообщения разделов: тон и роль объявления.

До правки шесть сообщений рисовались одной жёлтой плашкой: успех и отказ не
различались, а `docs_notice` вообще не объявлялся. Тест фиксирует два контракта:
тон пишется вместе с текстом, а ошибка уходит в `role=alert`, успех — в
`role=status`.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from src.application.errors import (
    ApplicationError,
    InvalidCommandError,
    MCPUnavailableError,
    ProviderUnavailableError,
    VersionConflictError,
)
from src.application.mcp.dto import MCPServerView
from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.i18n.catalog import CATALOGS, resolve
from src.ui_reflex.workspace.components.helpers import _local_notice
from src.ui_reflex.workspace.components.mcp import _mcp_content
from src.ui_reflex.workspace.components.memory import _memory_content
from src.ui_reflex.workspace.components.settings import _docs_content, _settings_content
from src.ui_reflex.workspace.docs_state import DocsState
from src.ui_reflex.workspace.llm_state import LlmSettingsState
from src.ui_reflex.workspace.mcp_state import McpState
from src.ui_reflex.workspace.memory_state import MemoryState
from src.ui_reflex.workspace.runs_state import RunsState
from src.ui_reflex.workspace.sections import (
    docs as docs_section,
    memory as memory_section,
    settings as settings_section,
)
from src.ui_reflex.workspace.sections.mcp import add_server
from src.ui_reflex.workspace.sections.notices import settle_load_notice
from src.ui_reflex.workspace.state import WorkspaceState

_USER = 'usr_notices'


def _props(component: Any) -> str:
    """Все props дерева рендера: строки вида `role:"alert"` как их отдаёт Reflex."""
    node = component.render()
    chunks: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            chunks.extend(str(prop) for prop in value.get('props', []) or [])
            for key, nested in value.items():
                if key != 'props':
                    walk(nested)
        elif isinstance(value, (list, tuple)):
            for nested in value:
                walk(nested)

    walk(node)
    return '\n'.join(chunks)


def test_local_notice_alerts_on_error_and_reports_success() -> None:
    """Отказ объявляется сразу, подтверждение — вежливо; роль не одна на оба случая."""
    # Arrange
    component = _local_notice(WorkspaceState.notice, WorkspaceState.notice_kind)

    # Act
    rendered = _props(component)

    # Assert
    assert 'role:"alert"' in rendered
    assert 'role:"status"' in rendered
    assert '"aria-live":"assertive"' in rendered
    assert '"aria-live":"polite"' in rendered


def test_local_notice_keeps_tone_in_token_pair() -> None:
    """Тон из состояния даёт пару токенов, а не палитру Radix."""
    # Act
    rendered = _props(_local_notice('текст', 'error'))

    # Assert
    assert '--sis-danger-bg' in rendered
    assert '--sis-danger-text' in rendered
    assert 'color:"gray"' in rendered


@pytest.mark.parametrize(
    ('state_class', 'field'),
    [
        (MemoryState, 'memory_notice_kind'),
        (McpState, 'mcp_notice_kind'),
        (LlmSettingsState, 'llm_notice_kind'),
        (DocsState, 'docs_notice_kind'),
    ],
)
def test_workspace_notices_declare_a_tone(state_class: Any, field: str) -> None:
    """У каждого локального сообщения есть тон: иначе плашка снова одного цвета."""
    # Act
    state = state_class(_reflex_internal_init=True, init_substates=False)

    # Assert
    assert getattr(state, field) == 'info'


def test_share_notice_declares_a_tone() -> None:
    """Панель ссылок чата различает успех и отказ тем же полем тона."""
    # Arrange
    state = ChatState(_reflex_internal_init=True, init_substates=False)

    # Act
    state._set_share_notice('Ссылка создана', 'success')

    # Assert
    assert state.share_notice == 'Ссылка создана'
    assert state.share_notice_kind == 'success'


class _MemoryService:
    """Фейк памяти: мутация либо проходит, либо падает."""

    def __init__(self, *, failure: Exception | None = None) -> None:
        self._failure = failure

    async def confirm(self, command: Any) -> None:
        del command
        if self._failure is not None:
            raise self._failure


def _memory_view() -> Any:
    return SimpleNamespace(
        memories=[],
        memory_read_paused=False,
        memory_write_paused=False,
        memory_notice='',
        memory_notice_kind='info',
        memory_read_enabled=True,
        memory_show_history=False,
    )


async def test_memory_success_and_failure_get_different_tones() -> None:
    """Подтверждение записи и отказ мутации не сливаются в один янтарный тон."""

    async def _reload() -> None:
        return None

    # Arrange: успешная мутация.
    success_view = _memory_view()
    await memory_section.confirm(
        success_view,
        cast('Any', SimpleNamespace(memory_service=_MemoryService())),
        user_id=_USER,
        memory_id='6f9619ff-8b86-d011-b42d-00c04fc964ff',
        revision='1',
        reload=_reload,
    )

    # Act: отказ мутации.
    failure_view = _memory_view()
    await memory_section.confirm(
        failure_view,
        cast('Any', SimpleNamespace(memory_service=_MemoryService(failure=RuntimeError('down')))),
        user_id=_USER,
        memory_id='6f9619ff-8b86-d011-b42d-00c04fc964ff',
        revision='1',
        reload=_reload,
    )

    # Assert
    assert success_view.memory_notice_kind == 'success'
    assert failure_view.memory_notice_kind == 'error'


class _McpChangeService:
    """Фейк мутаций MCP: возвращает сервер или падает."""

    def __init__(self, *, failure: Exception | None = None) -> None:
        self._failure = failure

    async def add_server(self, command: Any) -> MCPServerView:
        del command
        if self._failure is not None:
            raise self._failure
        return MCPServerView('srv-1', 'example', 'https://mcp.example.test', 'active', 1, False, '', ())


async def test_mcp_added_and_failed_get_different_tones() -> None:
    """Добавление сервера — успех, сбой каталога — отказ."""

    async def _reload() -> None:
        return None

    # Arrange
    success_view = SimpleNamespace(mcp_notice='', mcp_notice_kind='info', _mcp_tokens={})
    failure_view = SimpleNamespace(mcp_notice='', mcp_notice_kind='info', _mcp_tokens={})

    # Act
    await add_server(
        success_view,
        cast('Any', SimpleNamespace(user_mcp_change_service=_McpChangeService())),
        user_id=_USER,
        form_data={'name': 'example', 'url': 'https://mcp.example.test'},
        reload=_reload,
    )
    await add_server(
        failure_view,
        cast('Any', SimpleNamespace(user_mcp_change_service=_McpChangeService(failure=RuntimeError('down')))),
        user_id=_USER,
        form_data={'name': 'example', 'url': 'https://mcp.example.test'},
        reload=_reload,
    )

    # Assert
    assert success_view.mcp_notice_kind == 'success'
    assert failure_view.mcp_notice_kind == 'error'


class _McpCatalog:
    """Фейк каталога MCP: перечитывание раздела отдаёт пустой список."""

    async def list_servers(self, query: Any) -> list[Any]:
        del query
        return []


def _mcp_state(monkeypatch: pytest.MonkeyPatch, change: Any) -> McpState:
    """McpState с поддельным каталогом и уже подтверждённым владельцем."""
    container = SimpleNamespace(user_mcp_service=_McpCatalog(), user_mcp_change_service=change)
    monkeypatch.setattr('src.ui_reflex.workspace.mcp_state.get_app_container', lambda: container)

    class _Principal:
        locale = 'ru'

        async def ensure_valid(self) -> str:
            return _USER

    async def _get_state(_: Any, _cls: Any) -> Any:
        return _Principal()

    monkeypatch.setattr(McpState, 'get_state', _get_state)
    state = McpState(_reflex_internal_init=True, init_substates=False)
    state.mcp_enabled = True
    return state


@pytest.mark.parametrize(
    ('failure', 'expected'),
    [
        (
            MCPUnavailableError('MCP-сервер недоступен: проверьте URL и ключ доступа.'),
            CATALOGS['ru']['errors.mcp_unavailable'],
        ),
        (
            InvalidCommandError('Пользовательский MCP-сервер должен использовать HTTPS.'),
            CATALOGS['ru']['errors.invalid_command'],
        ),
        (RuntimeError('down'), resolve('workspace.mcp.notice_action_failed')),
    ],
)
async def test_failed_add_server_reason_survives_reload(
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    expected: str,
) -> None:
    """Отказ добавления виден пользователю после перечитывания раздела.

    Перечитывание каталога — часть самого действия: если оно стирает сообщение,
    причина отказа остаётся только в логе сервера.
    """
    # Arrange: сообщение прошлого успеха не должно пережить новый отказ.
    state = _mcp_state(monkeypatch, _McpChangeService(failure=failure))
    state.mcp_notice = 'Сервер добавлен. Подтвердите нужные инструменты.'
    state.mcp_notice_kind = 'success'

    # Act
    await state.add_mcp_server({'name': 'example', 'url': 'http://mcp.example.test'})

    # Assert
    assert state.mcp_notice == expected
    assert state.mcp_notice_kind == 'error'


async def test_added_server_notice_survives_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    """Подтверждение добавления остаётся на экране после перечитывания каталога."""
    # Arrange
    state = _mcp_state(monkeypatch, _McpChangeService())

    # Act
    await state.add_mcp_server({'name': 'example', 'url': 'https://mcp.example.test'})

    # Assert
    assert 'Сервер добавлен' in state.mcp_notice
    assert state.mcp_notice_kind == 'success'


async def test_failed_action_on_disabled_layer_keeps_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ операции на выключенном слое не подменяется объяснением состояния."""
    # Arrange: перечитывание после отказа видит выключенный слой.
    state = _mcp_state(monkeypatch, _McpChangeService(failure=ApplicationError('MCP-сервер недоступен.')))
    state.mcp_enabled = False

    # Act
    await state.add_mcp_server({'name': 'example', 'url': 'https://mcp.example.test'})

    # Assert
    assert state.mcp_notice == CATALOGS['ru']['errors.internal']
    assert 'MCP-сервер недоступен.' not in state.mcp_notice
    assert state.mcp_notice_kind == 'error'


async def test_disabled_layer_load_explains_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Обычная загрузка выключенного слоя объясняет состояние вместо прошлого сообщения."""
    # Arrange
    state = _mcp_state(monkeypatch, _McpChangeService())
    state.mcp_enabled = False
    state.mcp_notice = 'Сервер добавлен. Подтвердите нужные инструменты.'
    container = SimpleNamespace(user_mcp_service=_McpCatalog())

    # Act
    await state.load_section_data(cast('Any', container), user_id=_USER)

    # Assert
    assert state.mcp_notice == resolve('workspace.mcp.notice_disabled')
    assert state.mcp_notice_kind == 'info'


async def test_mcp_notice_resets_when_section_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сообщение «Подключений» принадлежит разделу и не всплывает при возврате."""
    # Arrange: сообщение родилось в действии собственного состояния раздела.
    mcp = _mcp_state(monkeypatch, _McpChangeService(failure=ApplicationError('MCP-сервер недоступен.')))
    await mcp.add_mcp_server({'name': 'example', 'url': 'https://mcp.example.test'})
    assert mcp.mcp_notice == CATALOGS['ru']['errors.internal']

    state = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    state.section = 'mcp'

    async def _principal(_: Any) -> str:
        return _USER

    async def _get_state(_: Any, cls: Any) -> Any:
        if cls is McpState:
            return mcp
        raise LookupError('нет соседнего состояния в этом тесте')

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)
    monkeypatch.setattr(WorkspaceState, '_load_section', _noop)
    monkeypatch.setattr(WorkspaceState, '_load_notifications_state', _noop)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', SimpleNamespace)

    # Act
    await state.open_section('today')

    # Assert
    assert mcp.mcp_notice == ''
    assert mcp.mcp_notice_kind == 'info'


class _MemoryCatalog:
    """Фейк памяти: список читается, мутация падает."""

    def __init__(self, *, failure: Exception | None = None) -> None:
        self._failure = failure

    async def list_memories(self, query: Any) -> list[Any]:
        del query
        return []

    async def user_state(self, user_id: str) -> Any:
        del user_id
        return SimpleNamespace(read_paused=False, write_paused=False)

    async def confirm(self, command: Any) -> None:
        del command
        if self._failure is not None:
            raise self._failure

    async def set_pinned(self, command: Any) -> None:
        del command
        if self._failure is not None:
            raise self._failure


def _memory_state(monkeypatch: pytest.MonkeyPatch, service: Any) -> MemoryState:
    """MemoryState с поддельной памятью и уже подтверждённым владельцем."""
    monkeypatch.setattr(
        'src.ui_reflex.workspace.memory_state.get_app_container',
        lambda: SimpleNamespace(memory_service=service),
    )

    class _Principal:
        locale = 'ru'

        async def ensure_valid(self) -> str:
            return _USER

    async def _get_state(_: Any, _cls: Any) -> Any:
        return _Principal()

    monkeypatch.setattr(MemoryState, 'get_state', _get_state)
    state = MemoryState(_reflex_internal_init=True, init_substates=False)
    state.memory_read_enabled = True
    return state


async def test_failed_memory_confirm_reason_survives_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ подтверждения памяти виден после перечитывания списка.

    Перечитывание входит в само действие: если оно стирает сообщение, причина
    отказа остаётся только в логе сервера.
    """
    # Arrange: сообщение прошлого успеха не должно пережить новый отказ.
    state = _memory_state(monkeypatch, _MemoryCatalog(failure=VersionConflictError('stale')))
    state.memory_notice = 'Запись подтверждена.'
    state.memory_notice_kind = 'success'

    # Act
    await state.confirm_memory('6f9619ff-8b86-d011-b42d-00c04fc964ff', '1')

    # Assert
    assert state.memory_notice == 'Запись изменилась. Обновите и повторите.'
    assert state.memory_notice_kind == 'error'


async def test_memory_action_without_message_clears_previous_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Действие без своего сообщения не оставляет на экране прошлый исход."""
    # Arrange
    state = _memory_state(monkeypatch, _MemoryCatalog())
    state.memory_notice = 'Запись подтверждена.'
    state.memory_notice_kind = 'success'

    # Act
    await state.toggle_memory_pin('6f9619ff-8b86-d011-b42d-00c04fc964ff', '1')

    # Assert
    assert state.memory_notice == ''
    assert state.memory_notice_kind == 'info'


async def test_memory_notice_resets_when_section_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сообщение памяти принадлежит разделу и не всплывает при возврате."""
    # Arrange: сообщение родилось в действии собственного состояния раздела.
    memory = _memory_state(monkeypatch, _MemoryCatalog(failure=VersionConflictError('stale')))
    await memory.confirm_memory('6f9619ff-8b86-d011-b42d-00c04fc964ff', '1')
    assert memory.memory_notice == 'Запись изменилась. Обновите и повторите.'

    state = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    state.section = 'memory'

    async def _principal(_: Any) -> str:
        return _USER

    async def _get_state(_: Any, cls: Any) -> Any:
        if cls is MemoryState:
            return memory
        raise LookupError('нет соседнего состояния в этом тесте')

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)
    monkeypatch.setattr(WorkspaceState, '_load_section', _noop)
    monkeypatch.setattr(WorkspaceState, '_load_notifications_state', _noop)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', SimpleNamespace)

    # Act
    await state.open_section('today')

    # Assert
    assert memory.memory_notice == ''
    assert memory.memory_notice_kind == 'info'


class _LlmCatalog:
    """Фейк каталога провайдеров: добавление пополняет список, сбой — отказ."""

    def __init__(self, *, failure: Exception | None = None) -> None:
        self._failure = failure
        self.policy = SimpleNamespace(enabled=True)
        self._providers: list[Any] = []

    async def list_providers(self, *, user_id: str) -> list[Any]:
        del user_id
        return list(self._providers)

    def server_provider(self) -> Any:
        return None

    async def add(self, command: Any) -> Any:
        if self._failure is not None:
            raise self._failure
        self._providers.append(
            SimpleNamespace(
                provider_id='prv-1',
                label=command.label,
                base_url=command.base_url,
                compatibility=command.compatibility,
                default_model=command.default_model,
                models=list(command.models),
                enabled=True,
                requires_api_key=True,
            )
        )
        return SimpleNamespace(provider_id='prv-1')

    async def set_enabled(self, command: Any) -> None:
        del command

    async def delete(self, command: Any) -> None:
        self._providers = [item for item in self._providers if item.provider_id != command.provider_id]


def _llm_state(monkeypatch: pytest.MonkeyPatch, service: Any) -> LlmSettingsState:
    """LlmSettingsState с поддельным каталогом провайдеров и подтверждённым владельцем."""
    monkeypatch.setattr(
        'src.ui_reflex.workspace.llm_state.get_app_container',
        lambda: SimpleNamespace(user_llm_service=service),
    )

    class _Principal:
        locale = 'ru'

        async def ensure_valid(self) -> str:
            return _USER

    async def _get_state(_: Any, _cls: Any) -> Any:
        return _Principal()

    monkeypatch.setattr(LlmSettingsState, 'get_state', _get_state)
    return LlmSettingsState(_reflex_internal_init=True, init_substates=False)


async def test_added_provider_notice_survives_reload(monkeypatch: pytest.MonkeyPatch) -> None:
    """Подтверждение добавления провайдера остаётся после перечитывания каталога."""
    # Arrange
    state = _llm_state(monkeypatch, _LlmCatalog())

    # Act
    await state.add_llm_provider({'label': 'OpenCode', 'base_url': 'https://api.example.test', 'api_key': 'sk-test'})

    # Assert
    assert 'Провайдер добавлен' in state.llm_notice
    assert state.llm_notice_kind == 'success'


async def test_failed_provider_add_reason_is_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отказ добавления провайдера не молчит: ветка отказа не перечитывает каталог."""
    # Arrange
    state = _llm_state(monkeypatch, _LlmCatalog(failure=ProviderUnavailableError('down')))

    # Act
    await state.add_llm_provider({'label': 'OpenCode', 'base_url': 'https://api.example.test'})

    # Assert
    assert state.llm_notice == 'Провайдер модели недоступен.'
    assert state.llm_notice_kind == 'error'


async def test_provider_toggle_clears_previous_notice(monkeypatch: pytest.MonkeyPatch) -> None:
    """Переключение провайдера не имеет своего сообщения и не оставляет прошлое."""
    # Arrange: каталог непустой, иначе экран объясняет пустоту, а не молчит.
    state = _llm_state(monkeypatch, _LlmCatalog())
    await state.add_llm_provider({'label': 'OpenCode', 'base_url': 'https://api.example.test', 'api_key': 'sk-test'})
    state.llm_notice = 'Провайдер добавлен. Ключ хранится только в памяти сессии.'
    state.llm_notice_kind = 'success'

    # Act
    await state.toggle_llm_provider('prv-1', False)

    # Assert
    assert state.llm_notice == ''
    assert state.llm_notice_kind == 'info'


async def test_provider_delete_replaces_notice_with_catalog_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """После удаления экран объясняет пустой каталог, а не показывает прошлый успех."""
    # Arrange
    state = _llm_state(monkeypatch, _LlmCatalog())
    await state.add_llm_provider({'label': 'OpenCode', 'base_url': 'https://api.example.test', 'api_key': 'sk-test'})
    state.llm_notice = 'Провайдер добавлен. Ключ хранится только в памяти сессии.'
    state.llm_notice_kind = 'success'

    # Act
    await state.delete_llm_provider('prv-1')

    # Assert
    assert 'Провайдеров пока нет' in state.llm_notice
    assert state.llm_notice_kind == 'info'


async def test_llm_notice_resets_when_section_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сообщение настроек принадлежит разделу и не всплывает при возврате."""
    # Arrange: сообщение родилось в действии собственного состояния раздела.
    llm = _llm_state(monkeypatch, _LlmCatalog(failure=ProviderUnavailableError('down')))
    await llm.add_llm_provider({'label': 'OpenCode', 'base_url': 'https://api.example.test'})
    assert llm.llm_notice == 'Провайдер модели недоступен.'

    state = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    state.section = 'settings'

    async def _principal(_: Any) -> str:
        return _USER

    async def _get_state(_: Any, cls: Any) -> Any:
        if cls is LlmSettingsState:
            return llm
        raise LookupError('нет соседнего состояния в этом тесте')

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)
    monkeypatch.setattr(WorkspaceState, '_load_section', _noop)
    monkeypatch.setattr(WorkspaceState, '_load_notifications_state', _noop)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', SimpleNamespace)

    # Act
    await state.open_section('today')

    # Assert
    assert llm.llm_notice == ''
    assert llm.llm_notice_kind == 'info'


@pytest.mark.parametrize(
    ('explanation', 'keep_notice', 'current_notice', 'expected'),
    [
        ('слой выключен', True, '', 'слой выключен'),
        ('слой выключен', False, '', 'слой выключен'),
        ('', False, '', ''),
        ('', True, 'прежнее', 'прежнее'),
        ('слой выключен', True, 'MCP-сервер недоступен.', 'MCP-сервер недоступен.'),
    ],
)
def test_settle_load_notice_contract(
    explanation: str,
    keep_notice: bool,
    current_notice: str,
    expected: str,
) -> None:
    """Сообщение действия приоритетнее объяснения; обычная загрузка пишет объяснение."""
    # Arrange
    written: list[str] = [current_notice]

    # Act
    settle_load_notice(
        written.append,
        explanation=explanation,
        keep_notice=keep_notice,
        current_notice=current_notice,
    )

    # Assert
    assert written[-1] == expected


def _section_workspace(monkeypatch: pytest.MonkeyPatch) -> WorkspaceState:
    """Workspace без контейнера: проверяется только сброс сообщений при переходе."""
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', SimpleNamespace)

    async def _principal(_: Any) -> str:
        return _USER

    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    return WorkspaceState(_reflex_internal_init=True, init_substates=False)


async def _switch_section(
    monkeypatch: pytest.MonkeyPatch,
    state: WorkspaceState,
    previous: str,
    target: str = 'today',
) -> None:
    """Перейти из `previous` в `target`, не читая раздел из БД."""

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(WorkspaceState, '_load_section', _noop)
    state.section = previous
    await state.open_section(target)


async def test_docs_notice_resets_when_section_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сообщение справки принадлежит разделу и не всплывает при возврате."""
    # Arrange: сообщение живёт в собственном состоянии раздела.
    docs = DocsState(_reflex_internal_init=True, init_substates=False)
    docs.docs_notice = 'Документ не найден.'
    docs.docs_notice_kind = 'error'
    state = _section_workspace(monkeypatch)

    async def _get_state(_: Any, cls: Any) -> Any:
        if cls is DocsState:
            return docs
        raise LookupError('нет соседнего состояния в этом тесте')

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)
    monkeypatch.setattr(WorkspaceState, '_load_section', _noop)
    monkeypatch.setattr(WorkspaceState, '_load_notifications_state', _noop)

    # Act
    await _switch_section(monkeypatch, state, 'docs')

    # Assert
    assert docs.docs_notice == ''
    assert docs.docs_notice_kind == 'info'


async def test_run_activity_notice_resets_when_section_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """След запуска принадлежит «Истории» и не всплывает при возврате."""
    # Arrange: лента действий живёт в собственном состоянии раздела.
    runs = RunsState(_reflex_internal_init=True, init_substates=False)
    runs.run_activity_for = 'run-1'
    runs.run_activity = [{'title': 'событие'}]
    runs.has_run_activity = True
    runs.run_activity_notice = 'Журнал запуска не прочитан.'
    state = _section_workspace(monkeypatch)

    async def _get_state(_: Any, cls: Any) -> Any:
        if cls is RunsState:
            return runs
        raise LookupError('нет соседнего состояния в этом тесте')

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)
    monkeypatch.setattr(WorkspaceState, '_load_section', _noop)
    monkeypatch.setattr(WorkspaceState, '_load_notifications_state', _noop)

    # Act
    await _switch_section(monkeypatch, state, 'history')

    # Assert
    assert runs.run_activity_notice == ''
    assert runs.run_activity_for == ''
    assert runs.run_activity == []
    assert runs.has_run_activity is False


async def test_settings_key_saved_and_probe_rejected_get_different_tones() -> None:
    """Сохранённый ключ — успех; отклонённый провайдером — отказ."""

    async def _reload() -> None:
        return None

    class _LlmService:
        async def get_owned(self, *, user_id: str, provider_id: str) -> Any:
            del user_id, provider_id
            return object()

        async def probe(self, *, user_id: str, provider_id: str, api_key: str) -> tuple[bool | None, str]:
            del user_id, provider_id, api_key
            return False, 'invalid_key'

    # Arrange
    view = SimpleNamespace(llm_providers=[], llm_notice='', llm_notice_kind='info', llm_enabled=True, _llm_keys={})

    # Act
    await settings_section.save_key(view, form_data={'provider_id': 'p1', 'api_key': 'sk-test'}, reload=_reload)
    saved_kind = view.llm_notice_kind
    await settings_section.test_key(
        view,
        cast('Any', SimpleNamespace(user_llm_service=_LlmService())),
        user_id=_USER,
        provider_id='p1',
    )

    # Assert
    assert saved_kind == 'success'
    assert view.llm_notice_kind == 'error'
    assert CATALOGS['ru']['workspace.settings.probe_invalid_key'] in view.llm_notice


@pytest.mark.parametrize(
    ('ok', 'reason', 'locale', 'expected_key'),
    [
        (True, 'answered', 'ru', 'workspace.settings.probe_answered'),
        (None, 'models_unavailable', 'en', 'workspace.settings.probe_models_unavailable'),
        (None, 'Проверка недоступна', 'en', 'workspace.settings.probe_unavailable'),
        (False, 'connection_failed', 'en', 'workspace.settings.probe_connection_failed'),
    ],
)
async def test_probe_reason_is_localized(
    ok: bool | None,
    reason: str,
    locale: str,
    expected_key: str,
) -> None:
    """Причина probe — машинный код; на экран выходит текст на языке аккаунта."""

    class _LlmService:
        async def get_owned(self, *, user_id: str, provider_id: str) -> Any:
            del user_id, provider_id
            return object()

        async def probe(self, *, user_id: str, provider_id: str, api_key: str) -> tuple[bool | None, str]:
            del user_id, provider_id, api_key
            return ok, reason

    view = SimpleNamespace(
        llm_providers=[],
        llm_notice='',
        llm_notice_kind='info',
        llm_enabled=True,
        _llm_keys={'p1': 'sk-test'},
        locale=locale,
    )

    await settings_section.test_key(
        view,
        cast('Any', SimpleNamespace(user_llm_service=_LlmService())),
        user_id=_USER,
        provider_id='p1',
    )

    assert CATALOGS[locale][expected_key] in view.llm_notice


async def test_docs_missing_document_is_an_error_notice() -> None:
    """Ненайденный документ объявляется как отказ, а не как нейтральная заметка."""
    # Arrange
    view = SimpleNamespace(
        docs=[], docs_selected='', docs_title='', docs_body='', docs_notice='', docs_notice_kind='info'
    )
    service = SimpleNamespace(read_document=lambda _relative: None)

    # Act
    await docs_section.open_document(view, cast('Any', service), 'missing.md')

    # Assert
    assert view.docs_notice_kind == 'error'


def test_mcp_disabled_state_renders_notice_once() -> None:
    """Выключенные коннекторы объясняет состояние раздела, а не литерал компонента.

    Два источника одного текста давали дубль в DOM: `mcp_notice` из загрузки и
    статичная подпись в компоненте. Текст принадлежит слою состояния.
    """
    rendered = _props(_mcp_content())

    assert 'mcp_notice' in rendered
    assert 'Пользовательские MCP-коннекторы выключены' not in rendered


@pytest.mark.parametrize(
    ('component', 'field'),
    [
        (_memory_content, 'memory_notice_kind'),
        (_mcp_content, 'mcp_notice_kind'),
        (_settings_content, 'llm_notice_kind'),
        (_docs_content, 'docs_notice_kind'),
    ],
)
def test_section_renders_notice_with_its_tone(component: Any, field: str) -> None:
    """Компонент раздела читает тон вместе с текстом, а не рисует одну заливку."""
    # Act
    rendered = _props(component())

    # Assert
    assert field in rendered
