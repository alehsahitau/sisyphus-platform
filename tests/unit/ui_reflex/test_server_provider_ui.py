"""Настройки: серверный провайдер стенда и загрузка его моделей.

Контракт: каталог `/models` показывается в настройках и обновляется явной
кнопкой; без настроенного провайдера карточки нет, а причина отказа видна.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

from src.application.llm.dto import ServerProviderView
from src.ui_reflex.workspace.components.settings import _settings_content
from src.ui_reflex.workspace.sections.settings import load_llm_providers, refresh_server_models

_USER = 'usr_server_provider'


class _LlmService:
    """Каталог: пустой список пользовательских провайдеров и серверный профиль."""

    policy = SimpleNamespace(enabled=True)

    def __init__(self, *, server: ServerProviderView | None = None, fail: Exception | None = None) -> None:
        self._server = server
        self._fail = fail
        self.refresh_calls = 0

    async def list_providers(self, *, user_id: str) -> list[Any]:
        return []

    async def available_app_providers(self, *, user_id: str) -> list[Any]:
        del user_id
        return []

    def server_provider(self) -> ServerProviderView | None:
        return self._server

    async def server_models(self, *, refresh: bool = False) -> tuple[str, ...]:
        if self._fail is not None:
            raise self._fail
        if not refresh or self._server is None:
            return self._server.models if self._server is not None else ()
        self.refresh_calls += 1
        return self._server.models


def _server(*, models: tuple[str, ...] = ('m1', 'm2')) -> ServerProviderView:
    return ServerProviderView(
        provider_id='server',
        label='Zen',
        base_url='https://api.example.com/v1',
        default_model='m1',
        models=models,
    )


def _view() -> Any:
    return SimpleNamespace(
        llm_providers=[],
        available_app_providers=[],
        llm_notice='',
        llm_notice_kind='info',
        llm_enabled=False,
        server_provider={},
        server_models=[],
    )


def _markup(component: Any) -> str:
    return json.dumps(component.render(), default=str, ensure_ascii=False).replace('\\"', '"')


async def test_load_shows_server_provider_from_cache() -> None:
    """Карточка провайдера и его модели приходят из кэша, без сетевого запроса."""
    # Arrange
    view = _view()
    service = _LlmService(server=_server())
    container = cast('Any', SimpleNamespace(user_llm_service=service))

    # Act
    await load_llm_providers(view, container, user_id=_USER)

    # Assert
    assert view.server_provider['label'] == 'Zen'
    assert view.server_models == ['m1', 'm2']
    assert service.refresh_calls == 0


async def test_refresh_server_models_updates_list() -> None:
    """Кнопка обновляет список и сообщает число моделей."""
    # Arrange
    view = _view()
    service = _LlmService(server=_server(models=('m3', 'm4', 'm5')))
    container = cast('Any', SimpleNamespace(user_llm_service=service))

    # Act
    await refresh_server_models(view, container)

    # Assert
    assert view.server_models == ['m3', 'm4', 'm5']
    assert service.refresh_calls == 1
    assert '3' in view.llm_notice


async def test_refresh_without_catalog_reports_missing() -> None:
    """Провайдер не настроен — обновление объясняет причину."""
    # Arrange
    view = _view()
    container = cast('Any', SimpleNamespace(user_llm_service=_LlmService()))

    # Act
    await refresh_server_models(view, container)

    # Assert
    assert view.server_models == []
    assert 'не настроен' in view.llm_notice
    assert view.llm_notice_kind == 'error'


def test_settings_screen_has_server_provider_controls() -> None:
    """В разметке есть карточка, кнопка с индикатором загрузки и бейджи моделей."""
    markup = _markup(_settings_content())

    assert '"data-server-provider":"true"' in markup
    assert '"data-action":"refresh-server-models"' in markup
    assert 'refresh_server_models' in markup
    # Кнопка не даёт запустить второй запрос и показывает ожидание.
    assert 'server_models_loading' in markup
    # Модели — бейджи на токенах (нейтральная пара), а не soft-палитра Radix.
    assert 'var(--sis-surface-muted-bg)' in markup
