"""Каталог подписей: плоские ключи, установка набора и серверный резолв.

Тексты — данные поставки (`config/i18n/*.toml`), а не настройка стенда. Модуль
не зависит от UI-фреймворка и infrastructure: каталог может быть установлен
валидированным `I18nConfig` на старте UI, а без установки читается с диска
лениво. Поэтому оговорка к ответу работает и в worker-процессе, который не
поднимает UI.

Каталог — мутабельное состояние процесса: `KEYS` пересобирается при установке,
поэтому потребители читают его после `install_catalogs`, а не захватывают
раннюю привязку.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.domain.entities.models import DEFAULT_LOCALE, USER_LOCALES

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'CATALOGS',
    'DEFAULT_LOCALE',
    'KEYS',
    'LOCALES',
    'SUPPORTED_LOCALES',
    'catalog_for',
    'flatten_catalog',
    'install_catalogs',
    'known_keys',
    'resolve',
    'validate_catalogs',
]

#: Порядок показа в переключателе языка; набор — контракт, порядок — презентация.
LOCALES: tuple[str, ...] = ('ru', 'en')
SUPPORTED_LOCALES: frozenset[str] = USER_LOCALES

#: Каталоги по локали; наполняются `install_catalogs` или ленивым чтением файлов.
CATALOGS: dict[str, dict[str, str]] = {}

#: Полный набор ключей (одинаков в обеих локалях); пересобирается при установке.
KEYS: frozenset[str] = frozenset()

_installed = False

#: Тот же шаблон, что у серверной проверки `I18nConfig`: имена без формата.
_PLACEHOLDER = re.compile(r'\{(\w+)\}')

#: Каталог лежит рядом с кодом, поэтому база не зависит от cwd стенда.
_REPO_ROOT = Path(__file__).resolve().parents[2]


def flatten_catalog(locale: str, node: Mapping[str, Any], *, prefix: tuple[str, ...] = ()) -> dict[str, str]:
    """Сложить секции TOML в плоские ключи и отвергнуть точку внутри имени.

    Args:
        locale: Локаль для текста ошибки.
        node: Разобранная секция `[catalogs.<locale>]`.
        prefix: Накопленный путь секции (для вложенных таблиц).

    Returns:
        Плоский словарь `nav.today -> text`.

    Raises:
        ValueError: Значение не строка или имя ключа содержит точку — иначе в
            файле снова появится скрытая вложенность рядом с секциями.
    """
    target: dict[str, str] = {}
    for key, value in node.items():
        if '.' in key:
            raise ValueError(
                f'каталог {locale!r}: ключ {key!r} содержит точку — '
                'оформите его секцией TOML ([catalogs.<locale>.<section>])'
            )
        path = (*prefix, key)
        if isinstance(value, dict):
            target.update(flatten_catalog(locale, value, prefix=path))
            continue
        if not isinstance(value, str):
            raise ValueError(f'каталог {locale!r}: значение {".".join(path)!r} должно быть строкой')
        target['.'.join(path)] = value
    return target


def _read_catalog_files(base_dir: Path | None = None) -> dict[str, dict[str, str]]:
    """Прочитать оба TOML каталога из `config/i18n`.

    Returns:
        Каталоги по локалям с плоскими ключами.
    """
    root = (base_dir or _REPO_ROOT) / 'config' / 'i18n'
    catalogs: dict[str, dict[str, str]] = {}
    for locale in LOCALES:
        data = tomllib.loads((root / f'{locale}.toml').read_text(encoding='utf-8'))
        catalogs[locale] = flatten_catalog(locale, data['catalogs'][locale])
    return catalogs


def install_catalogs(catalogs: Mapping[str, Mapping[str, str]]) -> None:
    """Заменить каталог процесса валидированным серверным набором.

    `KEYS` пересобирается на месте; серверные модули импортируют его после
    установки, поэтому привязка не устаревает.
    """
    global KEYS, _installed  # noqa: PLW0603 - константа пересобирается после установки серверного каталога
    for locale in LOCALES:
        CATALOGS[locale] = dict(catalogs[locale])
    KEYS = frozenset(CATALOGS[DEFAULT_LOCALE])
    _installed = True


def _ensure_loaded() -> None:
    """Лениво прочитать `config/i18n`, если каталог ещё не установлен."""
    if not _installed:
        catalogs = _read_catalog_files()
        validate_catalogs(catalogs)
        install_catalogs(catalogs)


def known_keys() -> frozenset[str]:
    """Вернуть набор ключей, гарантированно загрузив каталог."""
    _ensure_loaded()
    return KEYS


def catalog_for(locale: str) -> dict[str, str]:
    """Вернуть копию каталога локали; неизвестная локаль сводится к `DEFAULT_LOCALE`."""
    _ensure_loaded()
    return dict(CATALOGS.get(locale, CATALOGS[DEFAULT_LOCALE]))


def resolve(key: str, locale: str = DEFAULT_LOCALE, **values: object) -> str:
    """Вернуть подпись по ключу для серверного текста (без Reflex).

    Args:
        key: Плоский ключ каталога.
        locale: Язык интерфейса аккаунта.
        values: Плейсхолдеры шаблона (`{count}`, `{expires}`).

    Raises:
        KeyError: Ключа нет в каталоге: это ошибка программиста, а не ввод
            пользователя, поэтому отказ явный.
    """
    _ensure_loaded()
    if key not in KEYS:
        raise KeyError(f'Неизвестный ключ каталога: {key!r}')
    template = CATALOGS.get(locale, CATALOGS[DEFAULT_LOCALE])[key]
    return template.format(**values) if values else template


def validate_catalogs(catalogs: Mapping[str, Mapping[str, str]]) -> None:
    """Проверить паритет ключей, плейсхолдеров и непустые значения.

    Полнота `errors.<code>` остаётся серверной проверкой `I18nConfig`: иерархия
    ошибок живёт в application, но каталог не обязан знать её на уровне данных.

    Raises:
        ValueError: Наборы локалей или ключей расходятся, плейсхолдеры не
            совпадают, значение пустое или с пробелами по краям.
    """
    if set(catalogs) != SUPPORTED_LOCALES:
        raise ValueError(
            f'каталог должен содержать ровно локали {sorted(SUPPORTED_LOCALES)}, получено {sorted(catalogs)}'
        )
    base = catalogs[DEFAULT_LOCALE]
    if not base:
        raise ValueError(f'каталог {DEFAULT_LOCALE!r} пуст')
    _check_parity(catalogs, base)
    _check_values(catalogs)


def _check_parity(catalogs: Mapping[str, Mapping[str, str]], base: Mapping[str, str]) -> None:
    """Сверить ключи и плейсхолдеры не-базовых локалей с локалью по умолчанию.

    Raises:
        ValueError: Наборы ключей или плейсхолдеры расходятся.
    """
    for locale in sorted(SUPPORTED_LOCALES - {DEFAULT_LOCALE}):
        other = catalogs[locale]
        only_base = sorted(set(base) - set(other))
        only_other = sorted(set(other) - set(base))
        if only_base or only_other:
            raise ValueError(
                f'наборы ключей {DEFAULT_LOCALE!r} и {locale!r} расходятся: '
                f'нет в {locale!r}: {only_base[:10]}; лишние: {only_other[:10]}'
            )
        for key in sorted(base):
            base_placeholders = set(_PLACEHOLDER.findall(base[key]))
            other_placeholders = set(_PLACEHOLDER.findall(other[key]))
            if base_placeholders != other_placeholders:
                raise ValueError(
                    f'плейсхолдеры {key!r} расходятся: {DEFAULT_LOCALE}={sorted(base_placeholders)}, '
                    f'{locale}={sorted(other_placeholders)}'
                )


def _check_values(catalogs: Mapping[str, Mapping[str, str]]) -> None:
    """Отклонить пустые подписи и пробелы по краям.

    Raises:
        ValueError: Значение пустое или необрезанное.
    """
    for locale, catalog in catalogs.items():
        for key, text in catalog.items():
            if not text.strip():
                raise ValueError(f'{locale}: пустое значение {key!r}')
            if text != text.strip():
                raise ValueError(f'{locale}: пробелы по краям {key!r}')
