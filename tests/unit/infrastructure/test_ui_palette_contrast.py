"""Контраст бренд-палитры: токены проверяются парами в обеих темах.

Порог WCAG 2.2 AA: 4.5:1 для обычного текста, 3:1 для крупного текста, иконок,
границ интерактивных элементов и кольца фокуса. Тест читает действующий
`UiConfig`, поэтому смена цвета без пересчёта пары падает здесь, а не на
приёмке. Тёмная тема проверяется по второй половине пары `#светлая@#тёмная`.
"""

from __future__ import annotations

import pytest

from src.infrastructure.config.ui import TokenName, UiConfig

_TEXT = 4.5
_UI = 3.0


def _luminance(hex_color: str) -> float:
    """Относительная яркость цвета по WCAG 2.x."""
    raw = hex_color.lstrip('#')
    channels = [int(raw[index : index + 2], 16) / 255 for index in (0, 2, 4)]
    linear = [value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4 for value in channels]
    red, green, blue = linear
    return float(0.2126 * red + 0.7152 * green + 0.0722 * blue)


def _contrast(foreground: str, background: str) -> float:
    """Отношение контраста двух цветов по WCAG 2.x."""
    first, second = _luminance(foreground), _luminance(background)
    lighter, darker = max(first, second), min(first, second)
    return (lighter + 0.05) / (darker + 0.05)


#: Все схемы поставки: контраст проверяется по каждой, а не только по активной.
#: Источник — файл `config/ui.toml`, а не дефолты модели: вторая схема живёт
#: только в поставке, и проверка по `UiConfig()` молча покрывала бы один коралл.
_SHIPPED = UiConfig.load()
_PALETTES = sorted(_SHIPPED.palettes)


@pytest.fixture(params=_PALETTES, ids=_PALETTES, scope='module')
def ui(request: pytest.FixtureRequest) -> UiConfig:
    """Конфигурация с активной схемой: пары считаются по её токенам."""
    return _SHIPPED.model_copy(update={'default_palette': request.param})


def _fallback(ui: UiConfig, name: TokenName, mode: str) -> str | None:
    """Значение HEX-токена для темы; Radix-ссылка в матрице не участвует."""
    token = ui.tokens[name]
    assert token.light is not None, f'{name.value} должен быть HEX-токеном'
    return token.light if mode == 'light' else token.dark


def _value(ui: UiConfig, name: TokenName) -> str:
    """Светлое значение HEX-токена."""
    light = _fallback(ui, name, 'light')
    assert light is not None, name.value
    return light


def _dark_value(ui: UiConfig, name: TokenName) -> str:
    """Тёмное значение HEX-токена."""
    dark = _fallback(ui, name, 'dark')
    assert dark is not None, f'{name.value}: нет тёмной половины пары'
    return dark


_LIGHT_PAIRS = [
    (TokenName.TEXT_PRIMARY, TokenName.SURFACE_CARD, _TEXT),
    (TokenName.TEXT_SECONDARY, TokenName.SURFACE_CARD, _TEXT),
    (TokenName.TEXT_MUTED, TokenName.SURFACE_CARD, _TEXT),
    (TokenName.TEXT_SUBTLE, TokenName.SURFACE_CARD, _TEXT),
    (TokenName.TEXT_PRIMARY, TokenName.SURFACE_MUTED_BG, _TEXT),
    (TokenName.TEXT_SECONDARY, TokenName.SURFACE_MUTED_BG, _TEXT),
    (TokenName.TEXT_PRIMARY, TokenName.SURFACE_RAISED, _TEXT),
    (TokenName.TEXT_MUTED, TokenName.SURFACE_RAISED, _TEXT),
    (TokenName.ACCENT_TEXT, TokenName.SURFACE_CARD, _TEXT),
    (TokenName.ACCENT_TEXT, TokenName.ACCENT_SUBTLE_BG, _TEXT),
    # Знак и действие — разные роли: текст на знаке читается через `on_brand`,
    # а сам коралл знака проходит только графический порог на карточке.
    (TokenName.ON_BRAND, TokenName.ACCENT_BRAND, _TEXT),
    (TokenName.ACCENT_BRAND, TokenName.SURFACE_CARD, _UI),
    (TokenName.ON_ACCENT, TokenName.ACCENT_SOLID, _TEXT),
    (TokenName.ON_ACCENT, TokenName.ACCENT_SOLID_HOVER, _TEXT),
    (TokenName.ON_DANGER, TokenName.DANGER_SOLID, _TEXT),
    (TokenName.ON_DANGER, TokenName.DANGER_SOLID_HOVER, _TEXT),
    (TokenName.ON_SUCCESS, TokenName.SUCCESS_SOLID, _TEXT),
    (TokenName.ON_SUCCESS, TokenName.SUCCESS_SOLID_HOVER, _TEXT),
    (TokenName.WARNING_TEXT, TokenName.NOTICE_BG, _TEXT),
    (TokenName.SUCCESS_TEXT, TokenName.SUCCESS_BG, _TEXT),
    (TokenName.DANGER_TEXT, TokenName.DANGER_BG, _TEXT),
    (TokenName.DIFF_ADDED_TEXT, TokenName.DIFF_ADDED_BG, _TEXT),
    (TokenName.DIFF_REMOVED_TEXT, TokenName.DIFF_REMOVED_BG, _TEXT),
    (TokenName.KPI_UP_TEXT, TokenName.KPI_UP_BG, _TEXT),
    (TokenName.KPI_DOWN_TEXT, TokenName.KPI_DOWN_BG, _TEXT),
    (TokenName.HIGHLIGHT_TEXT, TokenName.HIGHLIGHT_BG, _TEXT),
    (TokenName.BORDER_CONTROL, TokenName.SURFACE_CARD, _UI),
    (TokenName.BORDER_CONTROL, TokenName.SURFACE_MUTED_BG, _UI),
    (TokenName.BORDER_CONTROL, TokenName.SURFACE_RAISED, _UI),
    (TokenName.FOCUS_RING, TokenName.SURFACE_CARD, _UI),
    (TokenName.FOCUS_RING, TokenName.SURFACE_MUTED_BG, _UI),
    # Лестница поверхностей: текст обязан читаться на любой роли, а не только
    # на карточке. До введения ролей эти пары не проверялись вовсе.
    (TokenName.TEXT_PRIMARY, TokenName.SURFACE_PAGE, _TEXT),
    (TokenName.TEXT_PRIMARY, TokenName.SURFACE_SUNKEN, _TEXT),
    (TokenName.TEXT_PRIMARY, TokenName.SURFACE_CHROME, _TEXT),
    (TokenName.TEXT_SECONDARY, TokenName.SURFACE_PAGE, _TEXT),
    (TokenName.TEXT_SECONDARY, TokenName.SURFACE_SUNKEN, _TEXT),
    (TokenName.TEXT_SECONDARY, TokenName.SURFACE_CHROME, _TEXT),
    (TokenName.TEXT_MUTED, TokenName.SURFACE_PAGE, _TEXT),
    (TokenName.TEXT_MUTED, TokenName.SURFACE_SUNKEN, _TEXT),
    (TokenName.TEXT_MUTED, TokenName.SURFACE_CHROME, _TEXT),
    # Placeholder встречается только на карточке и приподнятом поле ввода.
    (TokenName.TEXT_PLACEHOLDER, TokenName.SURFACE_CARD, _TEXT),
    (TokenName.TEXT_PLACEHOLDER, TokenName.SURFACE_RAISED, _TEXT),
    # Граница контрола — единственный признак поля, поэтому 3:1 к каждой
    # поверхности, на которой поле стоит.
    (TokenName.BORDER_CONTROL, TokenName.SURFACE_PAGE, _UI),
    (TokenName.BORDER_CONTROL, TokenName.SURFACE_SUNKEN, _UI),
    (TokenName.BORDER_CONTROL, TokenName.SURFACE_CHROME, _UI),
    # Роли, которые раньше делили акцент: у каждой свой токен и свой порог.
    (TokenName.NAV_ACTIVE_TEXT, TokenName.NAV_ACTIVE_BG, _TEXT),
    (TokenName.SELECTION_TEXT, TokenName.SELECTION_BG, _TEXT),
    (TokenName.TEXT_PRIMARY, TokenName.MESSAGE_USER_BG, _TEXT),
    (TokenName.TEXT_MUTED, TokenName.SURFACE_CHROME, _TEXT),
    (TokenName.TEXT_SUBTLE, TokenName.SURFACE_PAGE, _TEXT),
    (TokenName.TEXT_SUBTLE, TokenName.SURFACE_CHROME, _TEXT),
    (TokenName.TEXT_SUBTLE, TokenName.SURFACE_MUTED_BG, _TEXT),
    (TokenName.FOCUS_RING, TokenName.SURFACE_PAGE, _UI),
    (TokenName.FOCUS_RING, TokenName.SURFACE_CHROME, _UI),
]

_DARK_PAIRS = [
    (TokenName.TEXT_PRIMARY, TokenName.SURFACE_CARD, _TEXT),
    (TokenName.TEXT_SECONDARY, TokenName.SURFACE_CARD, _TEXT),
    (TokenName.TEXT_MUTED, TokenName.SURFACE_CARD, _TEXT),
    (TokenName.TEXT_SUBTLE, TokenName.SURFACE_CARD, _TEXT),
    (TokenName.TEXT_PRIMARY, TokenName.SURFACE_PAGE, _TEXT),
    (TokenName.TEXT_SECONDARY, TokenName.SURFACE_MUTED_BG, _TEXT),
    (TokenName.TEXT_PRIMARY, TokenName.SURFACE_RAISED, _TEXT),
    (TokenName.TEXT_MUTED, TokenName.SURFACE_RAISED, _TEXT),
    (TokenName.ACCENT_TEXT, TokenName.SURFACE_CARD, _TEXT),
    (TokenName.ACCENT_TEXT, TokenName.ACCENT_SUBTLE_BG, _TEXT),
    # Знак и действие — разные роли: текст на знаке читается через `on_brand`,
    # а сам коралл знака проходит только графический порог на карточке.
    (TokenName.ON_BRAND, TokenName.ACCENT_BRAND, _TEXT),
    (TokenName.ACCENT_BRAND, TokenName.SURFACE_CARD, _UI),
    (TokenName.ON_ACCENT, TokenName.ACCENT_SOLID, _TEXT),
    (TokenName.ON_ACCENT, TokenName.ACCENT_SOLID_HOVER, _TEXT),
    (TokenName.ON_DANGER, TokenName.DANGER_SOLID, _TEXT),
    (TokenName.ON_DANGER, TokenName.DANGER_SOLID_HOVER, _TEXT),
    (TokenName.ON_SUCCESS, TokenName.SUCCESS_SOLID, _TEXT),
    (TokenName.ON_SUCCESS, TokenName.SUCCESS_SOLID_HOVER, _TEXT),
    (TokenName.WARNING_TEXT, TokenName.NOTICE_BG, _TEXT),
    (TokenName.SUCCESS_TEXT, TokenName.SUCCESS_BG, _TEXT),
    (TokenName.DANGER_TEXT, TokenName.DANGER_BG, _TEXT),
    (TokenName.DIFF_ADDED_TEXT, TokenName.DIFF_ADDED_BG, _TEXT),
    (TokenName.DIFF_REMOVED_TEXT, TokenName.DIFF_REMOVED_BG, _TEXT),
    (TokenName.KPI_UP_TEXT, TokenName.KPI_UP_BG, _TEXT),
    (TokenName.KPI_DOWN_TEXT, TokenName.KPI_DOWN_BG, _TEXT),
    (TokenName.HIGHLIGHT_TEXT, TokenName.HIGHLIGHT_BG, _TEXT),
    (TokenName.BORDER_CONTROL, TokenName.SURFACE_CARD, _UI),
    (TokenName.BORDER_CONTROL, TokenName.SURFACE_RAISED, _UI),
    (TokenName.FOCUS_RING, TokenName.SURFACE_CARD, _UI),
    (TokenName.TEXT_PRIMARY, TokenName.SURFACE_SUNKEN, _TEXT),
    (TokenName.TEXT_PRIMARY, TokenName.SURFACE_CHROME, _TEXT),
    (TokenName.TEXT_SECONDARY, TokenName.SURFACE_PAGE, _TEXT),
    (TokenName.TEXT_SECONDARY, TokenName.SURFACE_SUNKEN, _TEXT),
    (TokenName.TEXT_SECONDARY, TokenName.SURFACE_CHROME, _TEXT),
    (TokenName.TEXT_MUTED, TokenName.SURFACE_PAGE, _TEXT),
    (TokenName.TEXT_MUTED, TokenName.SURFACE_SUNKEN, _TEXT),
    (TokenName.TEXT_MUTED, TokenName.SURFACE_CHROME, _TEXT),
    (TokenName.TEXT_PLACEHOLDER, TokenName.SURFACE_CARD, _TEXT),
    (TokenName.TEXT_PLACEHOLDER, TokenName.SURFACE_RAISED, _TEXT),
    (TokenName.BORDER_CONTROL, TokenName.SURFACE_PAGE, _UI),
    (TokenName.BORDER_CONTROL, TokenName.SURFACE_SUNKEN, _UI),
    (TokenName.BORDER_CONTROL, TokenName.SURFACE_CHROME, _UI),
    # Роли, которые раньше делили акцент: у каждой свой токен и свой порог.
    (TokenName.NAV_ACTIVE_TEXT, TokenName.NAV_ACTIVE_BG, _TEXT),
    (TokenName.SELECTION_TEXT, TokenName.SELECTION_BG, _TEXT),
    (TokenName.TEXT_PRIMARY, TokenName.MESSAGE_USER_BG, _TEXT),
    (TokenName.TEXT_MUTED, TokenName.SURFACE_CHROME, _TEXT),
    (TokenName.TEXT_SUBTLE, TokenName.SURFACE_PAGE, _TEXT),
    (TokenName.TEXT_SUBTLE, TokenName.SURFACE_CHROME, _TEXT),
    (TokenName.TEXT_SUBTLE, TokenName.SURFACE_MUTED_BG, _TEXT),
    (TokenName.FOCUS_RING, TokenName.SURFACE_PAGE, _UI),
    (TokenName.FOCUS_RING, TokenName.SURFACE_CHROME, _UI),
]


@pytest.mark.parametrize(('foreground', 'background', 'minimum'), _LIGHT_PAIRS)
def test_light_pair_meets_threshold(ui: UiConfig, foreground: TokenName, background: TokenName, minimum: float) -> None:
    """Светлая пара проходит порог AA для своей роли."""
    ratio = _contrast(_value(ui, foreground), _value(ui, background))

    assert ratio >= minimum, f'{foreground.value} на {background.value}: {ratio:.2f} < {minimum}'


@pytest.mark.parametrize(('foreground', 'background', 'minimum'), _DARK_PAIRS)
def test_dark_pair_meets_threshold(ui: UiConfig, foreground: TokenName, background: TokenName, minimum: float) -> None:
    """Тёмная пара проходит порог AA для своей роли."""
    ratio = _contrast(_dark_value(ui, foreground), _dark_value(ui, background))

    assert ratio >= minimum, f'{foreground.value} на {background.value} (dark): {ratio:.2f} < {minimum}'


def test_text_hierarchy_is_monotonic(ui: UiConfig) -> None:
    """Основной текст контрастнее вторичного, вторичный — приглушённого."""
    for background, primary, secondary, muted in (
        (
            _value(ui, TokenName.SURFACE_CARD),
            _value(ui, TokenName.TEXT_PRIMARY),
            _value(ui, TokenName.TEXT_SECONDARY),
            _value(ui, TokenName.TEXT_MUTED),
        ),
        (
            _dark_value(ui, TokenName.SURFACE_CARD),
            _dark_value(ui, TokenName.TEXT_PRIMARY),
            _dark_value(ui, TokenName.TEXT_SECONDARY),
            _dark_value(ui, TokenName.TEXT_MUTED),
        ),
    ):
        assert _contrast(primary, background) > _contrast(secondary, background)
        assert _contrast(secondary, background) > _contrast(muted, background)


def test_accent_roles_split_brand_and_action(ui: UiConfig) -> None:
    """Знак и действие — разные роли коралла, текст на знаке — через `on_brand`.

    Бренд-знак (`accent_brand`) проходит только графический порог 3:1 на
    карточке, поэтому его собственная пара с текстом — `on_brand`. Действие
    (`accent_solid`, `accent_text`) держит AA как текст; заливка и ссылка в
    светлой теме совпадают, в тёмной ссылка светлее ради контраста на холсте.
    """
    assert _value(ui, TokenName.ACCENT_SOLID) == _value(ui, TokenName.ACCENT_TEXT)
    assert _value(ui, TokenName.ACCENT_BRAND) != _value(ui, TokenName.ACCENT_SOLID)
    # В тёмной теме знак и заливка совпадают: #FF7A61 уже держит AA как текст,
    # но роль знака не равна роли ссылки — она светлее ради контраста на холсте.
    assert _dark_value(ui, TokenName.ACCENT_BRAND) != _dark_value(ui, TokenName.ACCENT_TEXT)

    for text, background in (
        (_value(ui, TokenName.ACCENT_TEXT), _value(ui, TokenName.SURFACE_CARD)),
        (_dark_value(ui, TokenName.ACCENT_TEXT), _dark_value(ui, TokenName.SURFACE_CARD)),
    ):
        assert _contrast(text, background) >= _TEXT


def test_surface_ladder_separates_canvas_card_and_well(ui: UiConfig) -> None:
    """Холст темнее карточки, колодец темнее карточки — в обеих темах.

    Без этого иерархия поверхностей невидима: в светлой теме карточка совпадала
    с холстом (1.000), а в тёмной «утопленная» поверхность была светлее
    карточки, то есть читалась как приподнятая.
    """
    for card, page, sunken in (
        (
            _value(ui, TokenName.SURFACE_CARD),
            _value(ui, TokenName.SURFACE_PAGE),
            _value(ui, TokenName.SURFACE_SUNKEN),
        ),
        (
            _dark_value(ui, TokenName.SURFACE_CARD),
            _dark_value(ui, TokenName.SURFACE_PAGE),
            _dark_value(ui, TokenName.SURFACE_SUNKEN),
        ),
    ):
        assert _luminance(card) > _luminance(page)
        assert _luminance(card) > _luminance(sunken)
        assert _contrast(card, page) >= 1.08


def test_accent_glyph_on_tinted_surface_meets_graphic_threshold(ui: UiConfig) -> None:
    """Глиф и текст на акцентной подложке держат порог графики 3:1.

    `accent_text` — та же роль действия, поэтому на tinted-поверхности она
    читается не хуже прежнего брендового коралла и в обеих темах.
    """
    for text, tile in (
        (_value(ui, TokenName.ACCENT_TEXT), _value(ui, TokenName.ACCENT_SUBTLE_BG)),
        (_dark_value(ui, TokenName.ACCENT_TEXT), _dark_value(ui, TokenName.ACCENT_SUBTLE_BG)),
    ):
        assert _contrast(text, tile) >= _UI


def test_semantic_fills_are_not_text_colors(ui: UiConfig) -> None:
    """Зелёная и красная заливки не годятся для текста и не различаются в сером."""
    for fill in (TokenName.KPI_UP_BG, TokenName.KPI_DOWN_BG):
        assert _contrast(_value(ui, fill), _value(ui, TokenName.SURFACE_CARD)) < _UI
        assert _contrast(_dark_value(ui, fill), _dark_value(ui, TokenName.SURFACE_CARD)) < _UI


def test_all_tokens_have_both_mode_values(ui: UiConfig) -> None:
    """Каждый точный цвет задан парой, иначе тёмная тема останется светлой."""
    for name, token in ui.tokens.items():
        if token.is_radix:
            assert token.palette is not None, name.value
            assert token.shade is not None, name.value
            continue
        assert token.light is not None, name.value
        assert token.dark is not None, f'{name.value}: нет тёмной половины'
        assert token.light.startswith('#'), name.value
        assert token.dark.startswith('#'), name.value
