# ty: ignore[invalid-argument-type, unknown-argument]
"""App-провайдеры LLM в настройках: read-model, state и read-only блок.

Блок показывает только доступные пользователю app-соединения (enabled,
user_selectable, allowlist моделей), не дублирует карточку серверного
провайдера и не раскрывает URL, ключи или ссылки на источники ключей.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from src.application.llm.catalog import ProviderCatalog
from src.application.llm.dto import AppProviderView
from src.application.llm.service import UserLLMProviderPolicy, UserLLMProviderService
from src.domain.llm_provider import LLMCompatibility
from src.domain.llm_resolution import ProviderConnection, ProviderSource
from src.ui_reflex.i18n import CATALOGS
from src.ui_reflex.workspace.components.settings import _settings_content
from src.ui_reflex.workspace.components.settings_llm import _app_providers_block
from src.ui_reflex.workspace.llm_state import LlmSettingsState
from src.ui_reflex.workspace.sections import settings as settings_section
from src.ui_reflex.workspace.sections.settings import load_llm_providers

if TYPE_CHECKING:
    import pytest

_USER = 'usr_app_providers'


class _NoUserLookupRepo:
    """Репозиторий пользовательских провайдеров, который нельзя читать для app-модели."""

    async def list_for_user(self, *, user_id: str) -> list[Any]:
        raise AssertionError(f'user repository must not be read: {user_id}')

    async def get(self, *, user_id: str, provider_id: str) -> Any:
        raise AssertionError(f'user repository must not be read: {user_id}/{provider_id}')


def _connection(
    provider_id: str,
    *,
    label: str = '',
    models: tuple[str, ...] = (),
    allowed_models: tuple[str, ...] = (),
    user_selectable: bool = True,
    enabled: bool = True,
) -> ProviderConnection:
    return ProviderConnection(
        provider_id=provider_id,
        source=ProviderSource.APP,
        label=label or provider_id.title(),
        base_url='https://secret.endpoint.invalid/v1',
        protocol=LLMCompatibility.OPENAI_CHAT,
        default_model=models[0] if models else '',
        models=models,
        allowed_models=allowed_models,
        user_selectable=user_selectable,
        enabled=enabled,
        requires_api_key=True,
        credential_ref='SECRET_CREDENTIAL_REF',
    )


def _markup(component: Any) -> str:
    return json.dumps(component.render(), default=str, ensure_ascii=False).replace('\\"', '"')


def _cond_true_values(component: Any, field: str) -> list[Any]:
    """True-ветки `rx.cond`, чьё условие ссылается на поле состояния."""
    found: list[Any] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if field in str(node.get('cond_state', '')):
                found.append(node.get('true_value'))
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)

    walk(component.render())
    return found


async def test_available_app_providers_filters_visibility_and_hides_secrets() -> None:
    """В read-model попадают только видимые включённые app-соединения без URL и ключей."""
    # Arrange
    connections = (
        _connection('alpha', label='Alpha', models=('m1', 'm2'), allowed_models=('m1',)),
        _connection('hidden', models=('h1',), user_selectable=False),
        _connection('disabled', models=('d1',), enabled=False),
        _connection('empty', models=()),
        _connection('server', label='Zen', models=('zen',)),
    )
    catalog = ProviderCatalog(app_connections=connections)
    service = UserLLMProviderService(
        repository=cast('Any', _NoUserLookupRepo()),
        policy=UserLLMProviderPolicy(enabled=True),
        catalog=catalog,
    )

    # Act
    views = await service.available_app_providers(user_id=_USER)

    # Assert
    assert [item.provider_id for item in views] == ['alpha']
    alpha = views[0]
    assert alpha.label == 'Alpha'
    assert alpha.default_model == 'm1'
    assert alpha.models == ('m1',)
    rendered = repr(views)
    assert 'secret.endpoint.invalid' not in rendered
    assert 'SECRET_CREDENTIAL_REF' not in rendered
    assert 'https://' not in rendered


def test_app_provider_view_has_no_url_or_credential_fields() -> None:
    """DTO описывает только безопасные поля отображения."""
    fields = set(AppProviderView.__dataclass_fields__)

    assert fields == {'provider_id', 'label', 'default_model', 'models'}
    assert not fields & {'base_url', 'credential_ref', 'api_key', 'headers'}


async def test_available_app_providers_excludes_server_from_legacy_builtin_catalog() -> None:
    """Серверный провайдер стенда остаётся отдельной карточкой, а другие app — видны."""
    service = UserLLMProviderService(
        repository=cast('Any', _NoUserLookupRepo()),
        builtin_models={'opencode': 'glm-5.3', 'server': 'zen-1'},
    )

    views = await service.available_app_providers(user_id=_USER)

    assert [item.provider_id for item in views] == ['opencode']
    assert views[0].models == ('glm-5.3',)


class _AppCatalogService:
    """Фейк каталога: app-провайдеры и отказ их чтения."""

    policy = SimpleNamespace(enabled=True)

    def __init__(
        self,
        providers: list[AppProviderView] | None = None,
        *,
        failure: Exception | None = None,
    ) -> None:
        self._providers = providers or []
        self._failure = failure
        self.requested_user_ids: list[str] = []

    async def list_providers(self, *, user_id: str) -> list[Any]:
        del user_id
        return []

    async def available_app_providers(self, *, user_id: str) -> list[AppProviderView]:
        self.requested_user_ids.append(user_id)
        if self._failure is not None:
            raise self._failure
        return list(self._providers)

    def server_provider(self) -> Any:
        return None


def _view() -> Any:
    return SimpleNamespace(
        llm_providers=[],
        available_app_providers=[],
        server_provider={},
        server_models=[],
        llm_notice='',
        llm_notice_kind='info',
        app_providers_notice='',
        app_providers_notice_kind='info',
        llm_enabled=False,
        locale='ru',
    )


async def test_load_llm_providers_exposes_safe_app_provider_state() -> None:
    """Загрузка настроек переносит в state только подпись, модели и безопасные id."""
    # Arrange
    view = _view()
    service = _AppCatalogService(
        [
            AppProviderView(
                provider_id='opencode',
                label='OpenCode',
                default_model='glm-5.3',
                models=('glm-5.3', 'glm-5.2'),
            )
        ]
    )

    # Act
    await load_llm_providers(view, SimpleNamespace(user_llm_service=service), user_id=_USER)

    # Assert
    assert service.requested_user_ids == [_USER]
    assert view.available_app_providers == [
        {
            'provider_id': 'opencode',
            'label': 'OpenCode',
            'default_model': 'glm-5.3',
            'models': ['glm-5.3', 'glm-5.2'],
        }
    ]
    rendered = repr(view.available_app_providers)
    for forbidden in ('https://', 'base_url', 'credential', 'api_key', 'headers'):
        assert forbidden not in rendered
    assert view.app_providers_notice == ''
    assert view.app_providers_notice_kind == 'info'


async def test_load_llm_providers_excludes_server_from_app_block() -> None:
    """Даже если сервис вернул `server`, блок настроек его не дублирует."""
    view = _view()
    service = _AppCatalogService(
        [
            AppProviderView('server', 'Zen', 'zen-1', ('zen-1',)),
            AppProviderView('opencode', 'OpenCode', 'glm-5.3', ('glm-5.3',)),
        ]
    )

    await load_llm_providers(view, SimpleNamespace(user_llm_service=service), user_id=_USER)

    assert [item['provider_id'] for item in view.available_app_providers] == ['opencode']


async def test_app_providers_failure_keeps_settings_alive(caplog: pytest.LogCaptureFixture) -> None:
    """Сбой чтения app-провайдеров даёт отдельное notice, WARNING без секретов и URL."""
    # Arrange
    view = _view()
    failed_endpoint = 'https://secret.endpoint.invalid/v1?api_key=SECRET_KEY'
    service = _AppCatalogService(failure=RuntimeError(f'catalog down {failed_endpoint}'))
    caplog.set_level(logging.WARNING, logger=settings_section._log.name)

    # Act
    await load_llm_providers(view, SimpleNamespace(user_llm_service=service), user_id=_USER)

    # Assert: список пуст, причина видна отдельным сообщением, llm_notice не затёрт.
    assert view.available_app_providers == []
    assert view.app_providers_notice == CATALOGS['ru']['workspace.settings.notice_app_providers_failed']
    assert view.app_providers_notice_kind == 'info'
    assert view.llm_notice == CATALOGS['ru']['workspace.settings.notice_empty']
    assert view.llm_notice_kind == 'info'
    for forbidden in ('https://', 'SECRET_KEY', 'secret.endpoint'):
        assert forbidden not in view.app_providers_notice
    records = [record for record in caplog.records if record.name == settings_section._log.name]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert records[0].getMessage() == 'workspace: app LLM-провайдеры не прочитаны'
    assert records[0].__dict__['user_id'] == _USER
    assert records[0].__dict__['action'] == 'load_available_app_providers'
    assert records[0].__dict__['error_type'] == 'RuntimeError'
    logged = records[0].getMessage() + repr(records[0].__dict__)
    for forbidden in ('https://', 'SECRET_KEY', 'secret.endpoint'):
        assert forbidden not in logged


async def test_successful_empty_app_providers_clears_failure_notice() -> None:
    """Успешная пустая выдача сбрасывает прежний сбой и не открывает блок."""
    # Arrange
    view = _view()
    view.app_providers_notice = 'прежний сбой'
    service = _AppCatalogService(providers=[])

    # Act
    await load_llm_providers(view, SimpleNamespace(user_llm_service=service), user_id=_USER)

    # Assert
    assert view.available_app_providers == []
    assert view.app_providers_notice == ''
    assert view.app_providers_notice_kind == 'info'


async def test_state_load_clears_app_providers_notice_on_empty_success() -> None:
    """State после успешной пустой выдачи скрывает блок и не держит прежний сбой."""
    # Arrange
    state = LlmSettingsState(_reflex_internal_init=True, init_substates=False)
    state.locale = 'ru'
    state.app_providers_notice = 'прежний сбой'

    # Act
    await state.load_section_data(SimpleNamespace(user_llm_service=_AppCatalogService()), user_id=_USER)

    # Assert
    assert state.available_app_providers == []
    assert state.has_app_providers is False
    assert state.app_providers_notice == ''
    assert state.app_providers_notice_kind == 'info'


def test_llm_state_exposes_app_providers_flag_and_resets() -> None:
    """Флаг блока зависит от непустого списка, а сброс очищает read-модель и notice."""
    state = LlmSettingsState(_reflex_internal_init=True, init_substates=False)
    assert state.has_app_providers is False
    assert state.app_providers_notice == ''
    assert state.app_providers_notice_kind == 'info'
    state.available_app_providers = [
        {
            'provider_id': 'opencode',
            'label': 'OpenCode',
            'default_model': 'glm-5.3',
            'models': ['glm-5.3'],
        }
    ]
    state.app_providers_notice = 'сбой'
    state.app_providers_notice_kind = 'warning'
    assert state.has_app_providers is True

    state.clear_notice()

    assert state.app_providers_notice == ''
    assert state.app_providers_notice_kind == 'info'

    state.app_providers_notice = 'сбой'
    state.app_providers_notice_kind = 'warning'
    state.reset_content()

    assert state.available_app_providers == []
    assert state.has_app_providers is False
    assert state.app_providers_notice == ''
    assert state.app_providers_notice_kind == 'info'


def test_app_providers_block_is_read_only_region_with_model_badges() -> None:
    """Блок — названная область без интерактивов, URL и ключей; модели — бейджи."""
    markup = _markup(_app_providers_block())

    assert '"data-app-providers":"true"' in markup
    assert 'role:"region"' in markup
    assert '"aria-label"' in markup
    assert 'settings.app_providers_title' in markup
    assert 'settings.app_providers_hint' in markup
    assert 'available_app_providers' in markup
    assert '"data-app-provider"' in markup
    assert '"data-app-provider-model"' in markup
    assert 'wordBreak' in markup
    assert 'overflowWrap' in markup
    assert 'wrap:"wrap"' in markup
    for forbidden in (
        'RadixThemesButton',
        'on_click',
        'data-action',
        'base_url',
        'credential_ref',
        'api_key',
        'headers',
    ):
        assert forbidden not in markup, forbidden


def test_settings_screen_gates_app_providers_block_by_flag() -> None:
    """Экран настроек рендерит блок по флагу, а сообщение сбоя — отдельной веткой."""
    markup = _markup(_settings_content())

    assert 'has_app_providers' in markup
    assert '"data-app-providers":"true"' in markup
    assert 'app_providers_notice' in markup
    assert 'app_providers_notice_kind' in markup


def test_app_providers_failure_notice_renders_without_provider_list() -> None:
    """Сообщение о сбое видно даже при пустом списке: ветка не вложена в блок."""
    branches = _cond_true_values(_settings_content(), 'app_providers_notice')

    assert branches, 'notice сбоя обязан быть отдельным условием, не под has_app_providers'
    rendered = json.dumps(branches, default=str, ensure_ascii=False).replace('\\"', '"')
    assert 'RadixThemesCallout.Root' in rendered
    assert 'app_providers_notice_kind' in rendered
    assert 'role:"status"' in rendered
