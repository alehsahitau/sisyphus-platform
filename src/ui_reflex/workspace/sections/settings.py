"""Read-модель настроек: пользовательские LLM-провайдеры без ключей."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from src.application.llm.dto import (
    DEFAULT_LLM_COMPATIBILITY,
    AddUserLLMProviderCommand,
    DeleteUserLLMProviderCommand,
    SetUserLLMProviderEnabledCommand,
)
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n.catalog import resolve
from src.ui_reflex.workspace.sections._common import locale_of, set_section_notice
from src.ui_reflex.workspace.sections.errors import llm_error
from src.ui_reflex.workspace.sections.notices import settle_load_notice

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from src.application.llm.service import UserLLMProviderService
    from src.bootstrap import AppContainer

__all__ = [
    'SettingsView',
    'add_provider',
    'clear_key',
    'delete_provider',
    'load_llm_providers',
    'save_key',
    'test_key',
    'toggle_provider',
]

_log = get_logger(__name__)

#: Идентификатор серверного провайдера стенда: у него отдельная карточка настроек.
_SERVER_PROVIDER_ID = 'server'


class SettingsView(Protocol):
    """Поля настроек, которые обновляет загрузка."""

    llm_providers: list[dict[str, str]]
    available_app_providers: list[dict[str, str | list[str]]]
    server_provider: dict[str, str]
    server_models: list[str]
    llm_notice: str
    llm_notice_kind: str
    app_providers_notice: str
    app_providers_notice_kind: str
    llm_enabled: bool
    locale: str


async def load_llm_providers(
    view: SettingsView,
    container: AppContainer,
    *,
    user_id: str,
    keep_notice: bool = False,
) -> None:
    """Прочитать каталог провайдеров и метаданные ключей из Secret Vault.

    Значения ключей не запрашиваются: в строку попадают только
    `key_configured` и короткая `key_hint`. `keep_notice` — перечитывание по
    следам действия: его сообщение остаётся на экране, а обычная загрузка
    раздела сообщение очищает.
    """
    service = container.user_llm_service
    view.llm_enabled = bool(service.policy.enabled)
    # Провайдер стенда не зависит от каталога пользователя: сбой последнего не
    # должен прятать уже настроенную модель по умолчанию.
    _load_server_provider(view, container)
    await _load_available_app_providers(view, service, user_id=user_id)
    try:
        views = await service.list_providers(user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - каталог не должен ломать настройки
        _log.warning('workspace: LLM-провайдеры не прочитаны', extra={'error_type': type(exc).__name__})
        view.llm_providers = []
        set_section_notice(view, 'llm', resolve('workspace.settings.notice_load_failed', locale_of(view)), 'error')
        return
    view.llm_providers = [
        {
            'provider_id': item.provider_id,
            'label': item.label,
            'base_url': item.base_url,
            'compatibility': item.compatibility,
            'default_model': item.default_model,
            'models': ', '.join(item.models),
            'enabled': '1' if item.enabled else '0',
            'requires_api_key': '1' if item.requires_api_key else '0',
            'key_present': '1' if item.key_configured else '0',
            'key_hint': item.key_hint,
        }
        for item in views
    ]
    if not view.llm_enabled:
        explanation = resolve('workspace.settings.notice_disabled', locale_of(view))
    elif not view.llm_providers:
        explanation = resolve('workspace.settings.notice_empty', locale_of(view))
    else:
        explanation = ''
    settle_load_notice(
        lambda text: set_section_notice(view, 'llm', text),
        explanation=explanation,
        keep_notice=keep_notice,
        current_notice=view.llm_notice,
    )


async def _load_available_app_providers(
    view: SettingsView,
    service: UserLLMProviderService,
    *,
    user_id: str,
) -> None:
    """Прочитать app-провайдеров, доступных пользователю для чата, без URL и ключей.

    Сбой не роняет настройки: список очищается, а причина остаётся отдельным
    мягким сообщением, не перетирая `llm_notice` пользовательских провайдеров.
    """
    try:
        providers = await service.available_app_providers(user_id=user_id)
    except Exception as exc:  # noqa: BLE001 - каталог не должен ломать настройки
        _log.warning(
            'workspace: app LLM-провайдеры не прочитаны',
            extra={
                'user_id': user_id,
                'action': 'load_available_app_providers',
                'error_type': type(exc).__name__,
            },
        )
        view.available_app_providers = []
        set_section_notice(
            view,
            'app_providers',
            resolve('workspace.settings.notice_app_providers_failed', locale_of(view)),
        )
        return
    set_section_notice(view, 'app_providers', '')
    view.available_app_providers = [
        {
            'provider_id': item.provider_id,
            'label': item.label,
            'default_model': item.default_model,
            'models': list(item.models),
        }
        for item in providers
        if item.provider_id != _SERVER_PROVIDER_ID
    ]


def _load_server_provider(view: SettingsView, container: AppContainer) -> None:
    """Показать серверного провайдера и модели из кэша, без сетевого запроса."""
    provider = container.user_llm_service.server_provider()
    if provider is None:
        view.server_provider = {}
        view.server_models = []
        return
    view.server_provider = {
        'provider_id': provider.provider_id,
        'label': provider.label,
        'base_url': provider.base_url,
        'default_model': provider.default_model,
    }
    view.server_models = list(provider.models)


async def refresh_server_models(
    view: SettingsView,
    container: AppContainer,
    *,
    reload: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Запросить каталог `/models` и обновить список моделей.

    Ключ провайдера не покидает контейнер: наружу уходят только идентификаторы
    моделей и подпись провайдера.
    """
    service = container.user_llm_service
    if service.server_provider() is None:
        set_section_notice(view, 'llm', resolve('workspace.settings.notice_server_missing', locale_of(view)), 'error')
        return
    try:
        models = await service.server_models(refresh=True)
    except Exception as exc:  # noqa: BLE001 - граница UI: каталог не должен ломать настройки
        _log.warning(
            'workspace: каталог моделей не прочитан',
            extra={'error_type': type(exc).__name__, 'code': str(getattr(exc, 'code', '') or '')},
        )
        set_section_notice(view, 'llm', llm_error(exc, locale_of(view)), 'error')
        return
    view.server_models = list(models)
    set_section_notice(
        view,
        'llm',
        resolve('workspace.settings.notice_server_models', locale_of(view), count=len(models)),
        'success',
    )
    if reload is not None:
        await reload()


async def add_provider(
    view: SettingsView,
    container: AppContainer,
    *,
    user_id: str,
    form_data: dict[str, str] | None,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Добавить провайдера и однократно передать ключ из формы в Secret Vault.

    Значение ключа не сохраняется в состоянии: если его не удалось записать в
    Vault, созданный провайдер удаляется, чтобы не оставалась полусобранная настройка.
    """
    data = form_data or {}
    api_key = str(data.get('api_key') or '').strip()
    provider_id = ''
    try:
        result = await container.user_llm_service.add(
            AddUserLLMProviderCommand(
                user_id=user_id,
                label=str(data.get('label') or ''),
                base_url=str(data.get('base_url') or ''),
                compatibility=str(data.get('compatibility') or DEFAULT_LLM_COMPATIBILITY),
                default_model=str(data.get('default_model') or ''),
                models=tuple(part.strip() for part in str(data.get('models') or '').replace('\n', ',').split(',')),
                allow_private=str(data.get('allow_private') or '') in {'1', 'on', 'true'},
            )
        )
        provider_id = result.provider_id
        if api_key:
            await container.user_llm_service.save_key(
                user_id=user_id,
                provider_id=provider_id,
                api_key=api_key,
            )
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'провайдер не добавлен',
            extra={'error_type': type(exc).__name__, 'code': str(getattr(exc, 'code', '') or '')},
        )
        if api_key and provider_id:
            await _rollback_provider(container, user_id=user_id, provider_id=provider_id)
        set_section_notice(view, 'llm', llm_error(exc, locale_of(view)), 'error')
        return
    set_section_notice(view, 'llm', resolve('workspace.settings.notice_added', locale_of(view)), 'success')
    await reload()


async def _rollback_provider(container: AppContainer, *, user_id: str, provider_id: str) -> None:
    """Удалить провайдера, для которого ключ не удалось сохранить в Vault."""
    if not provider_id:
        return
    try:
        await container.user_llm_service.delete(DeleteUserLLMProviderCommand(user_id=user_id, provider_id=provider_id))
    except Exception as exc:  # noqa: BLE001 - исходная ошибка важнее очистки
        _log.warning(
            'провайдер не откатан после ошибки сохранения ключа',
            extra={'provider_id': provider_id, 'error_type': type(exc).__name__},
        )


async def save_key(
    view: SettingsView,
    container: AppContainer,
    *,
    user_id: str,
    form_data: dict[str, str] | None,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Сохранить ключ провайдера в Secret Vault (write-only, без состояния)."""
    data = form_data or {}
    provider_id = str(data.get('provider_id') or '').strip()
    api_key = str(data.get('api_key') or '').strip()
    if not provider_id or not api_key:
        set_section_notice(view, 'llm', resolve('workspace.settings.notice_key_required', locale_of(view)), 'error')
        return
    try:
        await container.user_llm_service.save_key(
            user_id=user_id,
            provider_id=provider_id,
            api_key=api_key,
        )
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'ключ провайдера не сохранён',
            extra={'error_type': type(exc).__name__, 'code': str(getattr(exc, 'code', '') or '')},
        )
        set_section_notice(view, 'llm', llm_error(exc, locale_of(view)), 'error')
        return
    set_section_notice(view, 'llm', resolve('workspace.settings.notice_key_saved', locale_of(view)), 'success')
    await reload()


async def clear_key(
    view: SettingsView,
    container: AppContainer,
    *,
    user_id: str,
    provider_id: str,
    reload: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """Отозвать сохранённый ключ провайдера в Secret Vault."""
    try:
        await container.user_llm_service.clear_key(user_id=user_id, provider_id=provider_id)
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning(
            'ключ провайдера не удалён',
            extra={'error_type': type(exc).__name__, 'code': str(getattr(exc, 'code', '') or '')},
        )
        set_section_notice(view, 'llm', llm_error(exc, locale_of(view)), 'error')
        return
    set_section_notice(view, 'llm', resolve('workspace.settings.notice_key_cleared', locale_of(view)), 'success')
    if reload is not None:
        await reload()


_PROBE_REASON_KEYS: dict[str, str] = {
    'missing_key': 'workspace.settings.probe_missing_key',
    'connection_failed': 'workspace.settings.probe_connection_failed',
    'invalid_key': 'workspace.settings.probe_invalid_key',
    'request_failed': 'workspace.settings.probe_request_failed',
}


def _probe_detail(ok: bool | None, reason: str, locale: str) -> str:
    """Локализовать исход проверки ключа по машинной причине."""
    if ok is True:
        return resolve('workspace.settings.probe_answered', locale)
    if ok is False:
        return resolve(_PROBE_REASON_KEYS.get(reason, 'workspace.settings.notice_probe_failed'), locale)
    if reason == 'models_unavailable':
        return resolve('workspace.settings.probe_models_unavailable', locale)
    return resolve('workspace.settings.probe_unavailable', locale)


async def test_key(view: SettingsView, container: AppContainer, *, user_id: str, provider_id: str) -> None:
    """Проверить сохранённый ключ провайдера; значение резолвит сервер из Vault."""
    provider = await container.user_llm_service.get_owned(user_id=user_id, provider_id=provider_id)
    if provider is None:
        set_section_notice(view, 'llm', resolve('workspace.settings.notice_provider_missing', locale_of(view)), 'error')
        return
    try:
        ok, reason = await container.user_llm_service.probe(
            user_id=user_id,
            provider_id=provider_id,
        )
    except Exception as exc:  # noqa: BLE001 - граница UI
        _log.warning('workspace: проверка ключа упала', extra={'error_type': type(exc).__name__})
        set_section_notice(view, 'llm', resolve('workspace.settings.notice_probe_failed', locale_of(view)), 'error')
        return
    locale = locale_of(view)
    if ok is False and reason == 'missing_key':
        set_section_notice(view, 'llm', resolve('workspace.settings.notice_key_missing', locale))
        return
    detail = _probe_detail(ok, reason, locale)
    if ok is None:
        set_section_notice(view, 'llm', detail)
    elif ok:
        set_section_notice(
            view, 'llm', f'{resolve("workspace.settings.notice_key_accepted", locale)} {detail}', 'success'
        )
    else:
        set_section_notice(
            view, 'llm', f'{resolve("workspace.settings.notice_key_rejected", locale)} {detail}', 'error'
        )


async def toggle_provider(
    view: SettingsView,
    container: AppContainer,
    *,
    user_id: str,
    provider_id: str,
    enabled: bool,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Включить или выключить провайдера."""
    try:
        await container.user_llm_service.set_enabled(
            SetUserLLMProviderEnabledCommand(user_id=user_id, provider_id=provider_id, enabled=enabled)
        )
    except Exception as exc:  # noqa: BLE001 - граница UI
        set_section_notice(view, 'llm', llm_error(exc, locale_of(view)), 'error')
        return
    # У переключения нет своего сообщения: прошлый исход к нему не относится.
    set_section_notice(view, 'llm', '')
    await reload()


async def delete_provider(
    view: SettingsView,
    container: AppContainer,
    *,
    user_id: str,
    provider_id: str,
    reload: Callable[[], Awaitable[None]],
) -> None:
    """Удалить провайдера; его ключ в Vault отзывается сервисом."""
    try:
        await container.user_llm_service.delete(DeleteUserLLMProviderCommand(user_id=user_id, provider_id=provider_id))
    except Exception as exc:  # noqa: BLE001 - граница UI
        set_section_notice(view, 'llm', llm_error(exc, locale_of(view)), 'error')
        return
    # У удаления нет своего сообщения: прошлый исход к нему не относится.
    set_section_notice(view, 'llm', '')
    await reload()
