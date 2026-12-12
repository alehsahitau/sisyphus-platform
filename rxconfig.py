"""Конфигурация Reflex-приложения Sisyphus Platform.

`app_module_import` нужен, потому что приложение лежит в `src/ui_reflex`, а не в
каталоге `<app_name>/<app_name>.py`. Prod-режим Reflex слушает один порт.

Безопасный периметр по умолчанию:
    * backend слушает loopback, а не все интерфейсы;
    * CORS ограничен локальными origin'ами, а не `*`;
    * для внешнего доступа значения переопределяются через env.

CORS проверяется дважды: исходное значение `SISYPHUS_CORS_ALLOWED_ORIGINS` до
создания `rx.Config` и effective-значение после — framework применяет
`REFLEX_CORS_ALLOWED_ORIGINS` уже после наших проверок.

Значения периметра (`SISYPHUS_BACKEND_HOST`, `SISYPHUS_BACKEND_PORT`,
`SISYPHUS_CORS_ALLOWED_ORIGINS`) читаются через общий загрузчик dotenv-файлов
стенда (`environment/`), а при их отсутствии действуют безопасные дефолты:
`reflex compile` в образе и CI работают без `.env`-файлов.

Тема и публичные настройки представления читаются из `config/ui.toml`
через `UiConfig`; здесь остаётся только сборка framework config.
"""

import os

import reflex as rx

from src.infrastructure.config.env import load_env_file
from src.infrastructure.config.ui import UiConfig
from src.ui_reflex.design.theme import build_theme
from src.ui_reflex.runtime.framework_config import (
    DEFAULT_CORS_ORIGINS,
    parse_origins,
    parse_port,
    set_allowed_origins,
    validate_effective_origins,
)

# Reflex читает конфиг до импорта `src.ui_reflex.app`, поэтому dotenv-файлы
# стенда грузим здесь. Порядок обязателен: сначала файлы, затем значения.
load_env_file()

#: Презентационная конфигурация: тема, brand и публичные значения UI.
_UI = UiConfig.load()

#: CORS: только явные origin'ы. `*` запрещён, иначе любой сайт может ходить в backend.
_CORS_ORIGINS = parse_origins(
    os.getenv('SISYPHUS_CORS_ALLOWED_ORIGINS', DEFAULT_CORS_ORIGINS),
    source='SISYPHUS_CORS_ALLOWED_ORIGINS',
)

#: Backend по умолчанию доступен только с локальной машины; для внешнего доступа
#: задайте `SISYPHUS_BACKEND_HOST=0.0.0.0` осознанно (например, в контейнере).
_BACKEND_HOST = os.getenv('SISYPHUS_BACKEND_HOST', '127.0.0.1').strip() or '127.0.0.1'

#: Порт backend: дефолт совпадает с `EXPOSE`/`HEALTHCHECK` образа; стенд может
#: переопределить его, не пересобирая образ.
_BACKEND_PORT = parse_port(os.getenv('SISYPHUS_BACKEND_PORT', ''), source='SISYPHUS_BACKEND_PORT')

config = rx.Config(
    app_name='ui_reflex',
    app_module_import='src.ui_reflex.app',
    telemetry_enabled=False,
    show_built_with_reflex=False,
    backend_host=_BACKEND_HOST,
    backend_port=_BACKEND_PORT,
    cors_allowed_origins=_CORS_ORIGINS,
    # Предсжатые `.br`/`.gz` рядом с ассетами: brotli отдаётся, когда браузер его
    # принимает, gzip остаётся фолбэком. Без этого сборка генерирует только gzip.
    frontend_compression_formats=['brotli', 'gzip'],
    default_color_mode=_UI.theme.default_color_mode,
    # Тема задаётся плагином: в 0.11.0 `rx.App(theme=...)` — deprecated shortcut.
    # Sitemap включён по умолчанию и отключается только через `disable_plugins`;
    # доступ закрывают сессия и роуты, а не sitemap.
    plugins=[rx.plugins.RadixThemesPlugin(theme=build_theme(_UI))],
    disable_plugins=[rx.plugins.SitemapPlugin],
)

# Framework применяет `REFLEX_*`-override внутри `rx.Config`, поэтому исходная
# проверка `SISYPHUS_*` не гарантирует итоговую политику: `REFLEX_CORS_ALLOWED_ORIGINS=*`
# молча перезаписал бы allowlist. Валидируем то, что реально пойдёт в приложение.
_EFFECTIVE_CORS = validate_effective_origins(config.cors_allowed_origins, source='REFLEX_CORS_ALLOWED_ORIGINS')
#: Эти же origin'ы проверяют HTTP-роуты входа/выхода (CSRF-барьер).
set_allowed_origins(_EFFECTIVE_CORS)
