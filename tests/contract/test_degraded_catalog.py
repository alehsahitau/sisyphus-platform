"""Контракт реестра причин деградации: продюсеры, карта UI и обе локали.

Причина, которую пишет новый продюсер, без записи в карте и каталоге
показывается пользователю общим текстом предохранителя — то есть неверной
причиной. Поэтому набор кодов сверяется тремя сторонами, а не одним тестом
проекции на конкретный код.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from src.application.runs.dto import DEGRADED_REASONS
from src.ui_reflex.projection.chat_common import _DEGRADED_REASON_KEYS

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: Причина, которой нет у продюсеров: общий текст для кода вне реестра.
_DEFAULT_KEY = 'default'


def _degraded_keys(locale: str) -> set[str]:
    """Ключи секции `[catalogs.<locale>.chat.degraded]` из поставляемого TOML."""
    path = _REPO_ROOT / 'config' / 'i18n' / f'{locale}.toml'
    data = tomllib.loads(path.read_text(encoding='utf-8'))
    return set(data['catalogs'][locale]['chat']['degraded'])


def test_projection_map_covers_every_producer_reason() -> None:
    """Карта UI описывает ровно те причины, которые пишут продюсеры."""
    assert set(_DEGRADED_REASON_KEYS) == set(DEGRADED_REASONS)


def test_both_locales_describe_every_producer_reason() -> None:
    """RU и EN содержат запись на каждую причину плюс общий `default`."""
    expected = set(DEGRADED_REASONS) | {_DEFAULT_KEY}
    for locale in ('ru', 'en'):
        assert _degraded_keys(locale) == expected, locale
