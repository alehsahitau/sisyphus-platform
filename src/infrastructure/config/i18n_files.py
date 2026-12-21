"""Установка файлового каталога подписей в application-реестр.

Файлы `config/i18n/*.toml` — данные поставки; их чтение и проверка живут в
`I18nConfig`. Точки входа (UI и worker) вызывают установку до первого
`resolve`, чтобы application-слой не обращался к файловой системе.
"""

from __future__ import annotations

from src.application.i18n import install_catalogs
from src.infrastructure.config.i18n import I18nConfig

__all__ = ['install_catalog_files', 'load_catalog_files']


def load_catalog_files() -> dict[str, dict[str, str]]:
    """Прочитать и проверить оба каталога из `config/i18n`."""
    return {locale: dict(catalog) for locale, catalog in I18nConfig.load().catalogs.items()}


def install_catalog_files() -> None:
    """Установить проверенный файловый каталог в реестр application."""
    install_catalogs(load_catalog_files())
