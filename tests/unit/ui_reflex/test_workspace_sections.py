# ty: ignore[unknown-argument]
"""Коллабораторы workspace: read-модели без поднятия Reflex-состояния."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from tests.unit.infrastructure._observability_helpers import _capture_json_logs, _parse_json_lines
from tests.unit.ui_reflex.memory_support import FakeMemoryFacade, make_container, make_overview

from src.application.mcp.dto import MCPServerView
from src.infrastructure.logging import clear_log_context
from src.ui_reflex.i18n import CATALOGS
from src.ui_reflex.projection import mcp_server_view
from src.ui_reflex.workspace.memory_state import MemoryState
from src.ui_reflex.workspace.sections.history import load_runs
from src.ui_reflex.workspace.sections.lifecycle import delete_account
from src.ui_reflex.workspace.sections.mcp import (
    add_server,
    delete_server,
    load_mcp,
    refresh_tools,
    save_token,
)
from src.ui_reflex.workspace.sections.memory import forget_all, load_memory_section
from src.ui_reflex.workspace.sections.settings import (
    add_provider,
    delete_provider,
    load_llm_providers,
)

_USER = 'usr_sections'


class _McpService:
    """Фейк каталога MCP: отдаёт заданный результат или падает."""

    def __init__(self, *, servers: list[Any] | None = None, failure: Exception | None = None) -> None:
        self._servers = servers or []
        self._failure = failure

    async def list_servers(self, query: Any) -> list[Any]:
        if self._failure is not None:
            raise self._failure
        return self._servers


class _McpChangeService:
    """Фейк мутаций MCP: фиксирует команды и умеет падать."""

    def __init__(self, *, failure: Exception | None = None) -> None:
        self.failure = failure
        self.calls: list[str] = []

    def _record(self, name: str) -> None:
        if self.failure is not None:
            raise self.failure
        self.calls.append(name)

    async def add_server(self, command: Any) -> MCPServerView:
        self._record('add_server')
        return MCPServerView(
            server_id='srv-1',
            name='example',
            url='https://mcp.example.test',
            status='active',
            revision=1,
            allow_data_egress=False,
            last_error='',
            tools=(),
        )

    async def refresh_tools(self, command: Any) -> MCPServerView:
        self._record('refresh_tools')
        return MCPServerView('srv-1', 'example', 'https://mcp.example.test', 'active', 1, False, '', ())

    async def save_token(self, command: Any) -> MCPServerView:
        self._record('save_token')
        return MCPServerView('srv-1', 'example', 'https://mcp.example.test', 'active', 1, False, '', ())

    async def delete_server(self, command: Any) -> None:
        self._record('delete_server')


class _LlmService:
    """Фейк каталога LLM-провайдеров."""

    def __init__(self, *, enabled: bool, failure: Exception | None = None) -> None:
        self.policy = SimpleNamespace(enabled=enabled)
        self._failure = failure

    async def list_providers(self, *, user_id: str) -> list[Any]:
        if self._failure is not None:
            raise self._failure
        return []

    async def available_app_providers(self, *, user_id: str) -> list[Any]:
        del user_id
        return []

    def server_provider(self) -> Any:
        return None


class _LlmChangeService:
    """Фейк мутаций LLM-провайдеров."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def add(self, command: Any) -> Any:
        self.calls.append('add')
        return SimpleNamespace(provider_id='prv-1')

    async def save_key(self, *, user_id: str, provider_id: str, api_key: str) -> None:
        del user_id, provider_id, api_key
        self.calls.append('save_key')

    async def clear_key(self, *, user_id: str, provider_id: str) -> bool:
        del user_id, provider_id
        self.calls.append('clear_key')
        return True

    async def delete(self, command: Any) -> None:
        self.calls.append('delete')


def _mcp_view() -> Any:
    return SimpleNamespace(mcp_servers=[], mcp_tools=[], mcp_notice='', mcp_enabled=True)


def _settings_view() -> Any:
    return SimpleNamespace(llm_providers=[], llm_notice='', llm_notice_kind='info', llm_enabled=False, locale='ru')


async def test_load_mcp_empty_catalog_leaves_empty_state_to_section() -> None:
    """Пустой каталог — состояние списка: notice не дублирует пустоту."""
    # Arrange
    view = _mcp_view()
    container = cast('Any', SimpleNamespace(user_mcp_service=_McpService()))

    # Act
    await load_mcp(view, container, user_id=_USER)

    # Assert
    assert view.mcp_servers == []
    assert view.mcp_tools == []
    assert view.mcp_notice == ''


async def test_load_mcp_disabled_layer_still_explains_state() -> None:
    """Выключенные коннекторы объясняются notice, а не пустым каталогом."""
    # Arrange
    view = _mcp_view()
    view.mcp_enabled = False
    container = cast('Any', SimpleNamespace(user_mcp_service=_McpService()))

    # Act
    await load_mcp(view, container, user_id=_USER)

    # Assert
    assert 'Пользовательские MCP-коннекторы выключены' in view.mcp_notice


async def test_load_mcp_failure_keeps_workspace_alive() -> None:
    """Сбой каталога очищает раздел и даёт notice, а не роняет workspace."""
    view = _mcp_view()
    service = _McpService(failure=RuntimeError('catalog down'))
    container = cast('Any', SimpleNamespace(user_mcp_service=service))

    await load_mcp(view, container, user_id=_USER)

    assert view.mcp_servers == []
    assert view.mcp_tools == []
    assert 'Не удалось прочитать MCP-серверы' in view.mcp_notice


def test_mcp_server_view_localizes_stored_last_error() -> None:
    """Сырой серверный `last_error` не показывается в EN-интерфейсе как есть."""
    server = SimpleNamespace(
        server_id='srv-1',
        name='example',
        url='https://mcp.example.test',
        status='error',
        revision=2,
        allow_data_egress=False,
        last_error='MCP-сервер недоступен: проверьте URL и ключ доступа.',
        tools=(),
    )

    view = mcp_server_view(server, locale='en')

    assert view['last_error'] == CATALOGS['en']['errors.mcp_unavailable']
    assert 'проверьте' not in view['last_error']


async def test_load_llm_providers_disabled_explains_config() -> None:
    """Выключенный слой провайдеров объясняется в настройках."""
    view = _settings_view()
    container = cast('Any', SimpleNamespace(user_llm_service=_LlmService(enabled=False)))

    await load_llm_providers(view, container, user_id=_USER)

    assert view.llm_enabled is False
    assert view.llm_providers == []
    assert 'выключены' in view.llm_notice


async def test_load_llm_providers_failure_keeps_settings_alive() -> None:
    """Сбой каталога очищает список и даёт notice."""
    view = _settings_view()
    service = _LlmService(enabled=True, failure=RuntimeError('catalog down'))
    container = cast('Any', SimpleNamespace(user_llm_service=service))

    await load_llm_providers(view, container, user_id=_USER)

    assert view.llm_enabled is True
    assert view.llm_providers == []
    assert 'Не удалось прочитать провайдеров' in view.llm_notice


async def test_load_memory_section_reads_overview_and_files() -> None:
    """Обзор памяти даёт файлы, активную ревизию и паузы без дубля списков."""
    # Arrange
    view = MemoryState(_reflex_internal_init=True, init_substates=False)
    view.locale = 'ru'
    container = cast(
        'Any',
        make_container(
            facade=FakeMemoryFacade(
                overview=make_overview(read_paused=True, update_paused=False, inbox_count=2),
            )
        ),
    )

    # Act
    await load_memory_section(view, container, user_id=_USER)

    # Assert
    assert view.memory_loaded is True
    assert view.memory_enabled is True
    assert view.memory_active_revision == 2
    assert [item['path'] for item in view.memory_files] == ['MEMORY.md', 'notes/goals.md']
    assert view.memory_files[0]['is_core'] == '1'
    assert view.memory_read_paused is True
    assert view.memory_update_paused is False
    assert view.memory_inbox_count == 2
    assert view.memory_notice == ''


async def test_load_memory_section_disabled_layer_is_honest_without_requests() -> None:
    """Выключенная файловая память не читает файлы и показывает disabled-флаг."""
    # Arrange
    view = MemoryState(_reflex_internal_init=True, init_substates=False)
    view.locale = 'ru'
    facade = FakeMemoryFacade(overview=make_overview(enabled=False, curator_enabled=False, user_skills_enabled=False))
    status_query = make_container(facade=facade).get_memory_curation_status_query
    container = cast('Any', make_container(facade=facade, status_query=status_query))

    # Act
    await load_memory_section(view, container, user_id=_USER)

    # Assert
    assert view.memory_loaded is True
    assert view.memory_enabled is False
    assert view.memory_files == []
    assert view.memory_notice == ''
    assert facade.calls == [('overview', {'user_id': _USER})]
    assert status_query.calls == []


async def test_load_memory_section_failure_keeps_workspace_alive() -> None:
    """Сбой чтения памяти даёт notice и пустой список; WARNING несёт `user_id`."""
    # Arrange: фасад памяти падает, лог собирается в буфер.
    clear_log_context()
    buf, _ = _capture_json_logs()
    view = MemoryState(_reflex_internal_init=True, init_substates=False)
    view.locale = 'ru'
    facade = FakeMemoryFacade()
    facade.failures['overview'] = RuntimeError('memory down')
    container = cast('Any', make_container(facade=facade))

    # Act
    await load_memory_section(view, container, user_id=_USER)

    # Assert: workspace жив, отказ памяти сопоставим с владельцем.
    assert view.memory_enabled is False
    assert view.memory_load_error is True
    assert 'Не удалось прочитать память' in view.memory_notice
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'workspace: память не прочитана']
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert records[0]['user_id'] == _USER
    assert records[0]['error_type'] == 'RuntimeError'


async def test_load_runs_failure_logs_user_id() -> None:
    """Сбой истории запусков не теряет владельца в WARNING."""
    # Arrange: запрос истории падает.
    clear_log_context()
    buf, _ = _capture_json_logs()

    async def _fail(**_: Any) -> Any:
        raise RuntimeError('runs down')

    container = cast('Any', SimpleNamespace(list_runs_query=SimpleNamespace(execute=_fail)))
    view = cast('Any', SimpleNamespace(runs_limit=10, runs=None, locale='ru'))
    notices: list[str] = []

    def _notify(text: str, _kind: str = 'error') -> None:
        notices.append(text)

    # Act
    await load_runs(view, container, user_id=_USER, notify=_notify)

    # Assert: WARNING содержит владельца, notice выставлен.
    assert view.runs == []
    assert notices
    records = [item for item in _parse_json_lines(buf) if item['message'] == 'workspace: история запусков не прочитана']
    assert len(records) == 1
    assert records[0]['level'] == 'WARNING'
    assert records[0]['user_id'] == _USER
    assert records[0]['error_type'] == 'RuntimeError'


def _mcp_state_view() -> Any:
    return SimpleNamespace(
        mcp_servers=[],
        mcp_tools=[],
        mcp_notice='',
        mcp_notice_kind='info',
        mcp_enabled=True,
        locale='ru',
    )


class _Reload:
    """Счётчик перечитывания раздела после мутации."""

    def __init__(self) -> None:
        self.count = 0

    async def __call__(self) -> None:
        self.count += 1


async def test_add_server_passes_token_to_service_without_storing_it() -> None:
    """Ключ нового сервера уходит в прикладной сервис и не остаётся в view."""
    view = _mcp_state_view()
    service = _McpChangeService()
    container = cast('Any', SimpleNamespace(user_mcp_change_service=service))
    reload = _Reload()

    await add_server(
        view,
        container,
        user_id=_USER,
        form_data={'name': 'example', 'url': 'https://mcp.example.test', 'token': 'secret'},
        reload=reload,
    )

    assert service.calls == ['add_server']
    assert 'secret' not in repr(view.__dict__)
    assert 'Сервер добавлен' in view.mcp_notice
    assert reload.count == 1


async def test_save_token_without_value_does_not_call_service() -> None:
    """Пустой ключ не запускает discovery и не перечитывает раздел."""
    view = _mcp_state_view()
    service = _McpChangeService()
    container = cast('Any', SimpleNamespace(user_mcp_change_service=service))
    reload = _Reload()

    await save_token(view, container, user_id=_USER, form_data={'server_id': '', 'token': ''}, reload=reload)

    assert service.calls == []
    assert view.mcp_notice == 'Введите ключ сервера.'
    assert reload.count == 0


async def test_mcp_mutation_failure_keeps_notice_and_reloads() -> None:
    """Отказ каталога показывается безопасным текстом, раздел перечитывается."""
    view = _mcp_state_view()
    service = _McpChangeService(failure=RuntimeError('server down'))
    container = cast('Any', SimpleNamespace(user_mcp_change_service=service))
    reload = _Reload()

    await refresh_tools(view, container, user_id=_USER, server_id='srv-1', reload=reload)

    assert 'Не удалось выполнить действие с MCP-сервером' in view.mcp_notice
    assert reload.count == 1


async def test_delete_server_delegates_revocation_to_service() -> None:
    """Удаление сервера отзывает ключ силами прикладного сервиса, а не UI."""
    view = _mcp_state_view()
    service = _McpChangeService()
    container = cast('Any', SimpleNamespace(user_mcp_change_service=service))
    reload = _Reload()

    await delete_server(view, container, user_id=_USER, server_id='srv-1', reload=reload)

    assert service.calls == ['delete_server']
    assert view.mcp_notice == 'Сервер удалён.'
    assert reload.count == 1


async def test_add_provider_saves_key_in_vault_not_state() -> None:
    """Ключ нового провайдера сохраняется через Secret Vault, без state-копии."""
    view = _settings_view()
    service = _LlmChangeService()
    container = cast('Any', SimpleNamespace(user_llm_service=service))
    reload = _Reload()

    await add_provider(
        view,
        container,
        user_id=_USER,
        form_data={'label': 'OpenCode', 'base_url': 'https://api.example.test', 'api_key': 'secret'},
        reload=reload,
    )

    assert service.calls == ['add', 'save_key']
    assert 'secret' not in repr(view.__dict__)
    assert 'Провайдер добавлен' in view.llm_notice
    assert reload.count == 1


async def test_delete_provider_delegates_revocation_to_service() -> None:
    """Удаление провайдера отзывает ключ в сервисе, а не в состоянии UI."""
    view = _settings_view()
    service = _LlmChangeService()
    container = cast('Any', SimpleNamespace(user_llm_service=service))
    reload = _Reload()

    await delete_provider(view, container, user_id=_USER, provider_id='prv-1', reload=reload)

    assert service.calls == ['delete']
    assert reload.count == 1


class _UseCase:
    """Фейк use case: считает вызовы и умеет падать."""

    def __init__(self, *, result: Any = None, failure: Exception | None = None) -> None:
        self.calls = 0
        self._result = result
        self._failure = failure

    async def execute(self, **_: Any) -> Any:
        self.calls += 1
        if self._failure is not None:
            raise self._failure
        return self._result


class _LifecycleView:
    """Фейк состояния для удаления данных."""

    def __init__(self) -> None:
        self.notice = ''
        self.locale = 'ru'
        self.reset_calls = 0

    def _reset_after_auth(self) -> None:
        self.reset_calls += 1


async def test_delete_account_requires_exact_confirmation() -> None:
    """Без слова УДАЛИТЬ use case не вызывается, сессия остаётся."""
    view = _LifecycleView()
    use_case = _UseCase()
    container = cast('Any', SimpleNamespace(delete_account_use_case=use_case))

    removed = await delete_account(view, container, user_id=_USER, form_data={'confirm': 'нет'})

    assert removed is False
    assert use_case.calls == 0
    assert view.reset_calls == 0
    assert 'УДАЛИТЬ' in view.notice


async def test_delete_account_success_requires_logout() -> None:
    """Успешное удаление очищает персональные модели и требует logout."""
    view = _LifecycleView()
    use_case = _UseCase()
    container = cast('Any', SimpleNamespace(delete_account_use_case=use_case))

    removed = await delete_account(view, container, user_id=_USER, form_data={'confirm': 'удалить'})

    assert removed is True
    assert use_case.calls == 1
    assert view.reset_calls == 1
    assert view.notice == 'Аккаунт и данные удалены.'


async def test_delete_account_lowercase_confirmation_is_accepted() -> None:
    """Подтверждающее слово единообразно: нижний регистр и пробелы допустимы."""
    view = _LifecycleView()
    use_case = _UseCase()
    container = cast('Any', SimpleNamespace(delete_account_use_case=use_case))

    removed = await delete_account(view, container, user_id=_USER, form_data={'confirm': '  удалить '})

    assert removed is True
    assert use_case.calls == 1


async def test_memory_forget_all_reports_partial_storage_cleanup() -> None:
    """Частичная очистка хранилища не выдаётся за полную; скиллы и данные остаются."""
    # Arrange
    facade = FakeMemoryFacade()
    facade.forget_result = facade.forget_result.__class__(
        memory_epoch=1,
        revisions_removed=2,
        inbox_removed=1,
        content_cleaned=False,
    )
    container = cast('Any', make_container(facade=facade))
    view = MemoryState(_reflex_internal_init=True, init_substates=False)
    view.locale = 'ru'
    view.memory_enabled = True

    # Act
    await forget_all(view, container, user_id=_USER)

    # Assert
    assert [name for name, _ in facade.calls] == ['forget_all', 'overview']
    assert 'очищена не полностью' in view.memory_notice
    assert view.memory_files == []
