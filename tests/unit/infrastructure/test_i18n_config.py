"""Тесты конфигурации каталогов i18n: файлы, паритет, кэш и отказы.

Снапшот «тексты не изменились» лежит рядом с ридером
(`tests/unit/ui_reflex/test_i18n.py`): здесь проверяется именно загрузчик,
поэтому файлы пишутся во временный каталог и `base_dir` подменяется.
"""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING

import pytest

from src.application.identity.user_locale import SUPPORTED_LOCALES
from src.infrastructure.config.app_config import clear_config_cache
from src.infrastructure.config.i18n import I18nCatalogError, I18nConfig
from src.ui_reflex.i18n.catalog import CATALOGS

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _isolated_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Сбросить кэш и env-префикс: `I18nConfig` не читает env, но тест это фиксирует."""
    for name in list(os.environ):
        if name.startswith('SISYPHUS_I18N_'):
            monkeypatch.delenv(name, raising=False)
    clear_config_cache()
    yield
    clear_config_cache()


def _write_catalogs(root: Path, catalogs: dict[str, dict[str, str]]) -> None:
    """Записать `config/i18n/<locale>.toml` секциями, как в поставке."""
    target = root / 'config' / 'i18n'
    target.mkdir(parents=True, exist_ok=True)
    for locale, catalog in catalogs.items():
        tables: dict[str, dict[str, str]] = {}
        for key, value in catalog.items():
            parts = key.split('.')
            tables.setdefault('.'.join(parts[:-1]), {})[parts[-1]] = value
        lines: list[str] = []
        for table in sorted(tables, key=lambda name: (name.count('.'), name)):
            lines.append(f'[catalogs.{locale}.{table}]')
            lines.extend(f'{name} = {json.dumps(text, ensure_ascii=False)}' for name, text in tables[table].items())
        (target / f'{locale}.toml').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def _catalogs() -> dict[str, dict[str, str]]:
    """Копия поставленных каталогов для точечных правок."""
    return {locale: dict(catalog) for locale, catalog in CATALOGS.items()}


def test_shipped_files_load_into_config() -> None:
    """Репозиторные `config/i18n/*.toml` читаются оба и дают полный каталог."""
    config = I18nConfig.load()

    assert set(config.catalogs) == SUPPORTED_LOCALES
    assert len(config.catalogs['ru']) == len(CATALOGS['ru'])
    assert len(config.catalogs['ru']) == len(config.catalogs['en'])
    assert config.catalogs['ru']['nav.today'] == 'Сегодня'
    assert config.catalogs['en']['nav.today'] == 'Today'


def test_missing_file_fails_fast(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Один отсутствующий файл — падение с путём, а не пустой каталог."""
    catalogs = _catalogs()
    _write_catalogs(tmp_path, {'ru': catalogs['ru']})
    monkeypatch.setattr(I18nConfig, 'base_dir', tmp_path)

    with pytest.raises(FileNotFoundError, match=r'en\.toml'):
        I18nConfig.load()


def test_key_parity_is_enforced(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Лишний ключ в одной локали не превращается в пустую подпись другой."""
    catalogs = _catalogs()
    catalogs['en'].pop('nav.today')
    _write_catalogs(tmp_path, catalogs)
    monkeypatch.setattr(I18nConfig, 'base_dir', tmp_path)

    with pytest.raises(I18nCatalogError, match='наборы ключей'):
        I18nConfig.load()


def test_placeholder_mismatch_is_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Плейсхолдеры обязаны совпадать: иначе `format` упадёт или потеряет число."""
    catalogs = _catalogs()
    catalogs['en']['chat.activity.attempts.one'] = '{value} attempt'
    _write_catalogs(tmp_path, catalogs)
    monkeypatch.setattr(I18nConfig, 'base_dir', tmp_path)

    with pytest.raises(I18nCatalogError, match='плейсхолдеры'):
        I18nConfig.load()


def test_missing_error_translation_is_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Новый код `ApplicationError` без `errors.<code>` валит загрузку."""
    catalogs = _catalogs()
    catalogs['ru'].pop('errors.forbidden')
    catalogs['en'].pop('errors.forbidden')
    _write_catalogs(tmp_path, catalogs)
    monkeypatch.setattr(I18nConfig, 'base_dir', tmp_path)

    with pytest.raises(I18nCatalogError, match='forbidden'):
        I18nConfig.load()


def test_dotted_key_inside_section_is_rejected_with_hint(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Ключ с точкой внутри секции снова прячет вложенность — отказ с подсказкой."""
    _write_catalogs(tmp_path, _catalogs())
    target = tmp_path / 'config' / 'i18n' / 'ru.toml'
    target.write_text(
        target.read_text(encoding='utf-8').replace('today = ', '"nav.today" = ', 1),
        encoding='utf-8',
    )
    monkeypatch.setattr(I18nConfig, 'base_dir', tmp_path)

    with pytest.raises(I18nCatalogError, match='секцией TOML'):
        I18nConfig.load()


def test_check_invariants_rejects_wrong_locale_set_with_counts() -> None:
    """Проверка конфигурации использует общий application-валидатор и его сообщение."""
    config = I18nConfig.model_construct(catalogs={'ru': {'errors.forbidden': 'ru'}, 'de': {'errors.forbidden': 'de'}})

    with pytest.raises(ValueError, match=r'ровно локали .*получено'):
        config.check_invariants()


def test_env_cannot_override_catalogs(monkeypatch: pytest.MonkeyPatch) -> None:
    """`SISYPHUS_I18N_*` не участвует в источниках: текст не зависит от стенда."""
    monkeypatch.setenv('SISYPHUS_I18N_CATALOGS', '{"ru": {"nav.today": "HACK"}}')

    config = I18nConfig.load()

    assert config.catalogs['ru']['nav.today'] == 'Сегодня'


def test_profile_overlay_is_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """`ru.prod.toml` не читается: тексты одинаковы на всех стендах."""
    catalogs = _catalogs()
    _write_catalogs(tmp_path, catalogs)
    (tmp_path / 'config' / 'i18n' / 'ru.prod.toml').write_text(
        '[catalogs.ru.nav]\ntoday = "Prod"\n',
        encoding='utf-8',
    )
    monkeypatch.setattr(I18nConfig, 'base_dir', tmp_path)
    monkeypatch.setenv('APP_ENV', 'prod')

    assert I18nConfig.load().catalogs['ru']['nav.today'] == 'Сегодня'


def test_cache_returns_same_instance_until_cleared() -> None:
    """Кэш `load()` живёт до `clear_config_cache()`: тесты обязаны его сбрасывать."""
    first = I18nConfig.load()
    assert I18nConfig.load() is first

    clear_config_cache()

    assert I18nConfig.load() is not first
