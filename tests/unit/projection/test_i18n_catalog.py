"""Каталог i18n: единственный источник текстов — `config/i18n`, без копии в пакете.

Раньше автономный клиент читал bundled-копию внутри пакета, и тест сверял её с
каноном. Клиент вынесен в отдельный репозиторий, поэтому канон остался один:
`config/i18n/*.toml`.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from src.application.i18n import LOCALES, catalog_for, flatten_catalog, resolve, validate_catalogs

_REPO_ROOT = Path(__file__).resolve().parents[3]
_CANONICAL_DIR = _REPO_ROOT / 'config' / 'i18n'


def _canonical(locale: str) -> dict[str, str]:
    """Разобрать канонический TOML в плоские ключи."""
    data = tomllib.loads((_CANONICAL_DIR / f'{locale}.toml').read_text(encoding='utf-8'))
    return flatten_catalog(locale, data['catalogs'][locale])


def test_catalog_loads_from_config_i18n_only() -> None:
    """Резолв отдаёт ровно тексты `config/i18n` для обеих локалей."""
    for locale in LOCALES:
        assert catalog_for(locale) == _canonical(locale)

    assert resolve('nav.today', 'ru')
    assert resolve('nav.today', 'en') != resolve('nav.today', 'ru')


def test_no_bundled_catalog_in_package() -> None:
    """Копии каталога внутри исходников нет: канон живёт только в `config/i18n`."""
    assert not (_REPO_ROOT / 'packages').exists()
    assert not list((_REPO_ROOT / 'src').rglob('config/i18n'))


def test_validate_catalogs_rejects_key_drift() -> None:
    """Расхождение набора ключей — ошибка, а не пустая подпись в интерфейсе."""
    catalogs = {locale: _canonical(locale) for locale in LOCALES}
    broken = {locale: dict(catalog) for locale, catalog in catalogs.items()}
    broken['en'].pop('nav.today')

    with pytest.raises(ValueError, match='расходятся'):
        validate_catalogs(broken)
