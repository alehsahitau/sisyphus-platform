"""Состояние настроек LLM: провайдеры, серверный каталог и метаданные ключей Vault.

Ключи не хранятся в состоянии: форма передаёт значение один раз в Secret Vault,
а UI видит только `key_configured`/`key_hint` из метаданных.
"""

from __future__ import annotations

from collections.abc import AsyncIterator  # noqa: TC003 - Reflex резолвит аннотации в рантайме
from typing import Any

import reflex as rx

from src.application.identity.user_locale import DEFAULT_LOCALE
from src.bootstrap import get_app_container
from src.ui_reflex.workspace.sections import settings as settings_section
from src.ui_reflex.workspace.support import ensure_principal

__all__ = ['LlmSettingsState']


class LlmSettingsState(rx.State):
    """Пользовательские LLM-провайдеры владельца без публикации ключей."""

    #: Язык интерфейса из подтверждённой сессии — зеркало для read-моделей.
    locale: str = DEFAULT_LOCALE
    llm_providers: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    #: App-провайдеры установки, доступные пользователю в чате: только безопасные метаданные.
    available_app_providers: list[dict[str, str | list[str]]] = []  # noqa: RUF012 - class-level state Reflex
    #: Серверный провайдер стенда: подпись, модель по умолчанию и каталог.
    server_provider: dict[str, str] = {}  # noqa: RUF012 - class-level state Reflex
    server_models: list[str] = []  # noqa: RUF012 - class-level state Reflex
    #: Идёт запрос каталога `/models`: кнопка показывает загрузку и не дублирует клик.
    server_models_loading: bool = False
    llm_notice: str = ''
    llm_notice_kind: str = 'info'
    #: Сбой чтения app-провайдеров: отдельное сообщение, не затирающее `llm_notice`.
    app_providers_notice: str = ''
    app_providers_notice_kind: str = 'info'
    llm_enabled: bool = False
    #: Идёт проверка ключа конкретного провайдера: кнопка показывает ожидание.
    llm_testing: str = ''

    @rx.var
    def has_app_providers(self) -> bool:
        """Есть ли app-провайдеры установки, доступные пользователю для чата."""
        return bool(self.available_app_providers)

    @rx.var
    def has_server_provider(self) -> bool:
        """Настроен ли серверный провайдер стенда."""
        return bool(self.server_provider)

    @rx.var
    def has_server_models(self) -> bool:
        """Есть ли каталог моделей серверного провайдера."""
        return bool(self.server_models)

    async def load_section_data(self, container: Any, *, user_id: str, keep_notice: bool = False) -> None:
        """Plain-метод для оркестратора `_load_section('settings')`."""
        await settings_section.load_llm_providers(self, container, user_id=user_id, keep_notice=keep_notice)

    def reset_content(self) -> None:
        """Убрать провайдеров при смене/утрате principal."""
        self.locale = DEFAULT_LOCALE
        self.llm_providers = []
        self.available_app_providers = []
        self.server_provider = {}
        self.server_models = []
        self.server_models_loading = False
        self.llm_notice = ''
        self.llm_notice_kind = 'info'
        self.app_providers_notice = ''
        self.app_providers_notice_kind = 'info'
        self.llm_enabled = False
        self.llm_testing = ''

    def clear_notice(self) -> None:
        """Уход из раздела не показывает прошлое сообщение как состояние."""
        self.llm_notice = ''
        self.llm_notice_kind = 'info'
        self.app_providers_notice = ''
        self.app_providers_notice_kind = 'info'

    @rx.event
    async def add_llm_provider(self, form_data: dict[str, str] | None = None) -> None:
        """Добавить пользовательского провайдера и запомнить ключ в сессии."""
        await self._apply(settings_section.add_provider, form_data=form_data)

    @rx.event
    async def refresh_server_models(self) -> AsyncIterator[None]:
        """Перечитать каталог `/models` серверного провайдера.

        Флаг загрузки отдаётся клиенту до сетевого запроса (`yield`) и снимается
        в `finally`: кнопка показывает ожидание и не отправляет второй запрос.
        """
        if self.server_models_loading:
            return
        self.server_models_loading = True
        yield
        try:
            user_id = await ensure_principal(self)
            if user_id is None:
                return
            container = get_app_container()
            await settings_section.refresh_server_models(
                self,
                container,
                reload=self._reload(container, user_id),
            )
        finally:
            self.server_models_loading = False

    @rx.event
    async def save_llm_key(self, form_data: dict[str, str] | None = None) -> None:
        """Сохранить ключ провайдера напрямую в Secret Vault."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        container = get_app_container()
        await settings_section.save_key(
            self,
            container,
            user_id=user_id,
            form_data=form_data,
            reload=self._reload(container, user_id),
        )

    @rx.event
    async def clear_llm_key(self, provider_id: str) -> None:
        """Отозвать сохранённый ключ провайдера в Secret Vault."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        container = get_app_container()
        await settings_section.clear_key(
            self,
            container,
            user_id=user_id,
            provider_id=provider_id,
            reload=self._reload(container, user_id),
        )

    @rx.event
    async def test_llm_key(self, provider_id: str) -> AsyncIterator[None]:
        """Проверить ключ провайдера дешёвым запросом.

        Первый кадр включает индикатор на кнопке провайдера: сетевой probe идёт
        секунды, и без кадра клиент увидел бы «мёртвую» кнопку.
        """
        if self.llm_testing:
            return
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        self.llm_testing = provider_id
        try:
            yield
            await settings_section.test_key(self, get_app_container(), user_id=user_id, provider_id=provider_id)
        finally:
            self.llm_testing = ''

    @rx.event
    async def toggle_llm_provider(self, provider_id: str, enabled: bool) -> None:
        """Включить или выключить провайдера."""
        await self._apply(settings_section.toggle_provider, provider_id=provider_id, enabled=enabled)

    @rx.event
    async def delete_llm_provider(self, provider_id: str) -> None:
        """Удалить провайдера и отозвать его ключ в Vault."""
        await self._apply(settings_section.delete_provider, provider_id=provider_id)

    async def _apply(self, operation: Any, **kwargs: Any) -> None:
        """Выполнить действие над провайдером и перечитать каталог с его сообщением."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        container = get_app_container()
        await operation(
            self,
            container,
            user_id=user_id,
            reload=self._reload(container, user_id),
            **kwargs,
        )

    def _reload(self, container: Any, user_id: str) -> Any:
        """Перечитать каталог, сохранив сообщение о только что выполненном действии."""

        async def _run() -> None:
            await self.load_section_data(container, user_id=user_id, keep_notice=True)

        return _run
