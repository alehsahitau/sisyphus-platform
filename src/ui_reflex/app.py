"""Reflex-приложение Sisyphus: workspace-навигация, чат, HITL и история.

Точка входа для `reflex run` / `reflex compile`; конфигурация — корневой
`rxconfig.py` (`app_module_import='src.ui_reflex.app'`).
"""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import reflex as rx

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

from src.infrastructure.config.env import load_env_file

# Reflex UI не исполняет граф сам: процесс всегда работает в worker-режиме.
# `.env` нужен до создания контейнера (DATABASE_URL), иначе будет in-memory fallback.
load_env_file()
os.environ['SISYPHUS_RUN_EXECUTION_MODE'] = 'worker'

from src.application.errors import SecretsVaultUnavailableError  # noqa: E402 - bootstrap до первого запроса
from src.bootstrap import (  # noqa: E402 - bootstrap до первого запроса
    bootstrap_app_container,
    setup_observability,
    shutdown_observability,
)
from src.infrastructure.logging import get_logger  # noqa: E402 - логгер после загрузки `.env`
from src.ui_reflex.auth.routes import auth_app  # noqa: E402 - HttpOnly-сессия вне JS
from src.ui_reflex.auth.state import PrincipalState  # noqa: E402 - principal дочерних состояний
from src.ui_reflex.chat.share_components import shared_page  # noqa: E402 - страница read-only ссылки
from src.ui_reflex.chat.share_state import SharedChatState  # noqa: E402 - состояние просмотра по ссылке
from src.ui_reflex.chat.state import ActivityUiState, ChatState  # noqa: E402 - импорт после настройки окружения модуля
from src.ui_reflex.design.fonts import FONT_SANS, typography_css  # noqa: E402 - стиль после загрузки `.env`
from src.ui_reflex.design.layout import BRAND, UI  # noqa: E402 - бренд после загрузки `.env`
from src.ui_reflex.design.metadata import document_head, og_image_url, page_meta  # noqa: E402 - метаданные документа
from src.ui_reflex.design.theme import (  # noqa: E402 - CSS-переменные токенов
    accent_scale_css,
    composer_field_css,
    dark_tokens_css,
    floating_surfaces_css,
    geometry_style,
    motion_style,
    page_background_css,
    palette_override_css,
    portal_token_css,
    radius_style,
    selection_css,
    shadow_style,
    token_style,
)
from src.ui_reflex.runtime.pg_notify_listener import (  # noqa: E402 - слушатель после загрузки `.env`
    build_pg_notify_listener,
)
from src.ui_reflex.workspace.navigation import (  # noqa: E402 - карта заголовков разделов
    CATCH_ALL_ROUTE,
    DEEPLINK_ROUTE_PATTERNS,
    ROOT_ROUTE,
    SECTION_DESCRIPTIONS,
    SECTION_ROUTES,
    SECTION_TITLES,
    SHARE_ROUTE_PATTERN,
)
from src.ui_reflex.workspace.pages.chat import (  # noqa: E402 - страницы после загрузки `.env`
    chat_conversation_page,
    chat_page,
)
from src.ui_reflex.workspace.pages.docs import docs_page  # noqa: E402 - страницы после загрузки `.env`
from src.ui_reflex.workspace.pages.goals import goals_page  # noqa: E402 - страницы после загрузки `.env`
from src.ui_reflex.workspace.pages.history import history_page  # noqa: E402 - страницы после загрузки `.env`
from src.ui_reflex.workspace.pages.mcp import mcp_page  # noqa: E402 - страницы после загрузки `.env`
from src.ui_reflex.workspace.pages.memory import memory_page  # noqa: E402 - страницы после загрузки `.env`
from src.ui_reflex.workspace.pages.research import research_page  # noqa: E402 - страницы после загрузки `.env`
from src.ui_reflex.workspace.pages.review import (  # noqa: E402 - страницы после загрузки `.env`
    review_page,
    review_proposal_page,
)
from src.ui_reflex.workspace.pages.settings import settings_page  # noqa: E402 - страницы после загрузки `.env`
from src.ui_reflex.workspace.pages.today import (  # noqa: E402 - страницы после загрузки `.env`
    catch_all_page,
    root_page,
    today_page,
)
from src.ui_reflex.workspace.state import WorkspaceState  # noqa: E402 - on_load рабочей области

__all__ = ['app']

_log = get_logger(__name__)
_log.info('ui: режим исполнения worker включён принудительно')

# Индексировать страницы разрешено только на production: dev/test закрыты
# `noindex`, иначе служебный стенд попадает в выдачу. Ссылка и catch-all
# закрыты всегда — они не должны раскрывать существование разговора.
_INDEXABLE = UI.is_production

#: Одна OG-карточка продукта; при заданном base URL адрес абсолютный.
_OG_IMAGE = og_image_url(UI)

#: Карта схем для браузера: Radix-акцент и нейтраль каждой палитры. Значения
#: берутся из конфигурации, чтобы JS не дублировал имена и оттенки.
_PALETTE_MAP_SCRIPT = (
    'window.__sisPalettes='
    + json.dumps(
        {
            name: {
                'accent': palette.accent_color or UI.theme.accent_color,
                'gray': palette.gray_color or UI.theme.gray_color,
            }
            for name, palette in UI.palettes.items()
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    + ';'
)

# Токены идут через global style: `Theme._render` перезаписывает собственный `css`,
# а `App.style` попадает в `theme.styles.global.body`, откуда `--sis-*`
# наследуются узлом `.radix-themes`.
app = rx.App(
    html_lang=BRAND.html_lang,
    style={
        **token_style(UI),
        **shadow_style(UI),
        **geometry_style(UI),
        **motion_style(UI),
        # Радиусы Radix-контролов: `theme.radius` их не выражает (см. `radius_style`).
        **radius_style(UI),
        'fontFamily': FONT_SANS,
        'fontSize': UI.typography.body,
        'lineHeight': str(UI.typography.line_height),
    },
    stylesheets=['/reduced-motion.css', '/motion.css', '/time-of-day.css', '/anchors.css'],
    head_components=[
        # `shortcuts.js` — статический asset: keydown не гоняет событие на сервер.
        rx.script(src='/shortcuts.js'),
        # `transcript.js` держит ленту у нижней границы и копирует ответ: обе
        # операции браузерные, серверное состояние для них не нужно.
        rx.script(src='/transcript.js'),
        rx.script(src='/docs-links.js'),
        # Активный якорь локальной навигации (профиль, настройки, история).
        rx.script(src='/anchors.js'),
        # `composer-autosize.js` растит поле ввода до предела строк: высоту знает
        # только браузер, сервер её не вычисляет.
        rx.script(src='/composer-autosize.js'),
        # `mic.js` пишет голос и вставляет распознанный текст в поле ввода.
        rx.script(src='/mic.js'),
        # `lang.js` переносит `<html lang>` на язык аккаунта после гидратации.
        rx.script(src='/lang.js'),
        # Иконка темы зависит от часов устройства: сервер их не знает.
        rx.script(src='/time-of-day.js'),
        # Опрос разделов останавливается на скрытой вкладке: `document.hidden`
        # знает только браузер.
        rx.script(src='/visible-poll.js'),
        # Холст документа: при выключенном Radix-фоне роль `surface_page`.
        rx.el.style(page_background_css(UI)),
        # Токены на корне документа: порталы Radix не наследуют узел темы.
        rx.el.style(portal_token_css(UI)),
        # Поле ввода: видимая полоса прокрутки и цвет подсказки из токена.
        rx.el.style(composer_field_css()),
        # Всплывающие слои: Emotion привязал бы правило к узлу приложения, а
        # портал — соседний узел в body.
        rx.el.style(floating_surfaces_css(UI)),
        # Гарнитура объявлена на узле темы: `body` Radix перекрывает.
        rx.el.style(typography_css()),
        # Выделение текста — нейтральный токен, а не акцент действия.
        rx.el.style(selection_css()),
        # Заливка Radix-акцента объявлена на самом узле темы, поэтому
        # переопределение живёт в <style> и не теряется, как `style` на Theme.
        rx.el.style(accent_scale_css(UI)),
        # Тёмные значения точных цветов: класс `.dark` ставится на корень.
        rx.el.style(dark_tokens_css(UI)),
        # Схемы, отличные от поставки: выбираются атрибутом `data-sis-palette`.
        rx.el.style(palette_override_css(UI)),
        # Карта схем для `palette.js`: сырой тег, а не `rx.script` — тот
        # оборачивает Helmet и появляется только после монтирования React,
        # то есть уже после первого кадра с чужой схемой.
        rx.el.script(_PALETTE_MAP_SCRIPT),
        # Переносит выбор схемы из профиля на `<html>` (и в localStorage).
        rx.el.script(src='/palette.js'),
        # Иконки, manifest, theme-color и общая OG/Twitter-карточка.
        *document_head(UI),
    ],
    api_transformer=auth_app,
)


# Bootstrap контейнера — задача самого `rx.App`, а не lifespan `auth_app`.
# Coroutine-задачу Reflex планирует через create_task и не ждёт до
# `startup.complete`, поэтому регистрируем контекстный менеджер.
async def _startup_runtime() -> None:
    """Поднять контейнер и инициализировать наблюдаемость UI.

    UI отправляет accept-спан и передаёт его traceparent запуску; при
    `required=false` недоступный коллектор (или выключенная наблюдаемость)
    даёт выключенный handle и не роняет процесс. В production без валидного
    KEK Secret Vault старт прекращается с FATAL, чтобы не отвечать отказом на
    каждый запрос.
    """
    try:
        await bootstrap_app_container()
    except SecretsVaultUnavailableError as exc:
        _log.fatal(
            'ui: Secret Vault недоступен в production',
            extra={'error_type': type(exc).__name__, 'code': exc.code},
        )
        raise
    await setup_observability()


@asynccontextmanager
async def _bootstrap_lifespan() -> AsyncGenerator[None]:
    """Дождаться PG-контейнера и наблюдаемости до старта запросов; закрыть слой на выходе."""
    try:
        await _startup_runtime()
        yield
    finally:
        await shutdown_observability()


app.register_lifespan_task(_bootstrap_lifespan)


@asynccontextmanager
async def _notify_lifespan() -> AsyncGenerator[None]:
    """Поднять UI-слушатель LISTEN/NOTIFY после bootstrap и остановить на выходе.

    Выключенный `LISTEN_NOTIFY_ENABLED` — no-op; недоступный DSN или соединение
    переводят слушатель в `degraded`, а не останавливают UI: polling остаётся
    fallback'ом.
    """
    listener = build_pg_notify_listener(app)
    task: asyncio.Task[None] | None = None
    if listener is not None:
        task = asyncio.create_task(listener.run(), name='sisyphus_listen_notify')
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001 - остановка слушателя не должна ронять shutdown
                _log.warning(
                    'listen-notify: задача слушателя завершилась с ошибкой',
                    extra={'error_type': type(exc).__name__},
                )


app.register_lifespan_task(_notify_lifespan)
_ROUTE_LOAD = [
    PrincipalState.on_load,
    WorkspaceState.on_load_route,
    ChatState.on_load,
    ActivityUiState.apply_default,
]

#: Отдельная страница раздела: её модуль компилируется в свой route-чанк.
_SECTION_PAGES: dict[str, Callable[[], rx.Component]] = {
    'today': today_page,
    'chat': chat_page,
    'memory': memory_page,
    'mcp': mcp_page,
    'review': review_page,
    'goals': goals_page,
    'research': research_page,
    'history': history_page,
    'docs': docs_page,
    'settings': settings_page,
}

#: Deep-link получает собственный callable в модуле своего раздела.
_DEEPLINK_PAGES: dict[str, Callable[[], rx.Component]] = {
    'chat': chat_conversation_page,
    'review': review_proposal_page,
}


def _add_workspace_page(*, route: str, section: str) -> None:
    """Зарегистрировать маршрут workspace с заголовком и описанием раздела.

    Заголовок статический: тема разговора в `<title>` не попадает, в том
    числе получателю ссылки.
    """
    app.add_page(
        _SECTION_PAGES[section],
        route=route,
        title=SECTION_TITLES[section],
        description=SECTION_DESCRIPTIONS[section],
        image=_OG_IMAGE,
        meta=page_meta(
            UI,
            title=SECTION_TITLES[section],
            description=SECTION_DESCRIPTIONS[section],
            section=section,
            robots=not _INDEXABLE,
        ),
        on_load=_ROUTE_LOAD,
    )


# Ссылка на разговор: отдельная страница, без сайдбара и композера.
app.add_page(
    shared_page,
    route=SHARE_ROUTE_PATTERN,
    title=BRAND.name,
    description=BRAND.short_description,
    image=_OG_IMAGE,
    meta=page_meta(
        UI,
        title=BRAND.name,
        description=BRAND.short_description,
        section=None,
        robots=True,
    ),
    # Ссылка — capability: страница не требует сессии; `PrincipalState.on_load`
    # лишь подставляет язык аккаунта, если cookie уже есть (аноним остаётся RU).
    on_load=[PrincipalState.on_load, SharedChatState.on_load_share],
)
for _section, _route in SECTION_ROUTES.items():
    _add_workspace_page(route=_route, section=_section)
# Корень открывает «Сегодня», но живёт отдельным маршрутом от `/today`.
app.add_page(
    root_page,
    route=ROOT_ROUTE,
    title=SECTION_TITLES['today'],
    description=SECTION_DESCRIPTIONS['today'],
    image=_OG_IMAGE,
    meta=page_meta(
        UI,
        title=SECTION_TITLES['today'],
        description=SECTION_DESCRIPTIONS['today'],
        section='today',
        robots=not _INDEXABLE,
    ),
    on_load=[PrincipalState.on_load, WorkspaceState.on_load, ChatState.on_load, ActivityUiState.apply_default],
)
# Динамические маршруты получают статический заголовок раздела: canonical на
# корень раздела не ставим, иначе адрес документа подменялся бы списком.
for _section, _route in DEEPLINK_ROUTE_PATTERNS.items():
    app.add_page(
        _DEEPLINK_PAGES[_section],
        route=_route,
        title=SECTION_TITLES[_section],
        description=SECTION_DESCRIPTIONS[_section],
        image=_OG_IMAGE,
        meta=page_meta(
            UI,
            title=SECTION_TITLES[_section],
            description=SECTION_DESCRIPTIONS[_section],
            section=None,
            robots=not _INDEXABLE,
        ),
        on_load=_ROUTE_LOAD,
    )
# Неизвестный путь не отдаём 404: catch-all открывает «Сегодня» с объяснением.
app.add_page(
    catch_all_page,
    route=CATCH_ALL_ROUTE,
    title=BRAND.name,
    description=BRAND.short_description,
    image=_OG_IMAGE,
    meta=page_meta(
        UI,
        title=BRAND.name,
        description=BRAND.short_description,
        section=None,
        robots=True,
    ),
    on_load=_ROUTE_LOAD,
)

# Число маршрутов считается по факту регистрации: зашитое значение врёт при
# добавлении раздела и не помогает при разборе лога.
_log.info('ui: приложение собрано', extra={'routes': len(app._unevaluated_pages), 'execution_mode': 'worker'})
