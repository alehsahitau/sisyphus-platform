"""Тесты конфигурации оформления UI (`config/ui.toml`).

Проверяются модель, источники и инварианты без сборки Reflex: адаптер темы
проверяется отдельно в `tests/unit/ui_reflex/test_design.py`.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from src.infrastructure.config.app_config import clear_config_cache
from src.infrastructure.config.ui import ColorToken, ThemeSection, TokenName, TypographySection, UiConfig

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import Any

_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _isolated_sources(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """Изолировать env, базовый каталог конфигов и кэш экземпляров."""
    for name in list(os.environ):
        if name.startswith(('SISYPHUS_UI_', 'SISYPHUS_REFLEX_')):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('APP_CONFIG_DIR', str(tmp_path))
    monkeypatch.delenv('APP_ENV', raising=False)
    clear_config_cache()
    yield
    clear_config_cache()


def _write_config(root: Path, body: str, *, profile: str | None = None) -> None:
    """Записать `config/ui[.profile].toml` в изолированный каталог."""
    target = root / 'config'
    target.mkdir(exist_ok=True)
    suffix = f'.{profile}' if profile else ''
    (target / f'ui{suffix}.toml').write_text(body, encoding='utf-8')


def test_defaults_are_brand_palette() -> None:
    """Без файлов и env действует бренд-палитра с парами светлая/тёмная."""
    ui = UiConfig()

    assert ui.schema_version == 1
    assert ui.brand.name == 'Sisyphus'
    assert ui.brand.html_lang == 'ru'
    assert ui.theme.accent_color == 'tomato'
    assert ui.theme.gray_color == 'slate'
    assert ui.theme.radius == 'large'
    assert ui.theme.panel_background == 'solid'
    assert ui.theme.appearance == 'inherit'
    assert ui.theme.default_color_mode == 'system'
    assert ui.theme.has_background is False
    assert ui.radii.control == '8px'
    assert ui.radii.surface == '8px'
    assert ui.radii.card == '16px'
    assert ui.radii.pill == '999px'
    assert ui.typography.body == '0.875rem'
    assert ui.typography.display == '2.25rem'
    assert ui.typography.hero == '2.75rem'
    assert ui.typography.meta == '0.75rem'
    assert ui.typography.eyebrow_tracking == '0.1em'
    assert ui.typography.title_tracking == '-0.02em'
    assert ui.typography.line_height == 1.6
    assert ui.typography.title_line_height == 1.2
    assert ui.typography.heading_line_height == 1.3
    assert ui.typography.markdown_font_size == '0.9375rem'
    assert ui.typography.markdown_line_height == 1.75
    assert ui.spacing.gap_xs == '4px'
    assert ui.spacing.gap_lg == '24px'
    assert ui.sizes.touch_min == '44px'
    assert ui.sizes.touch_compact == '32px'
    assert ui.sizes.row == '40px'
    assert ui.sizes.composer_height == '64px'
    assert ui.icons.sm == 14
    assert ui.icons.xl == 20
    assert ui.borders.hairline == '1px'
    assert ui.borders.focus == '2px'
    assert ui.borders.accent == '3px'
    assert ui.motion.fast == '120ms'
    assert ui.motion.slow == '400ms'
    assert ui.shadows.card.startswith('0 1px 2px rgba(')
    assert ui.shadows.raised.count('rgba(') == 1
    assert set(ui.tokens) == set(TokenName)


def test_defaults_split_brand_sign_and_action_role() -> None:
    """Коралл знака и коралл действия — разные токены с разными порогами."""
    ui = UiConfig()

    assert ui.tokens[TokenName.TEXT_PRIMARY] == ColorToken(light='#293039', dark='#E9EBED')
    # Знак и действие — разные роли: коралл знака проходит только как графика,
    # текст на нём читается через `on_brand`.
    assert ui.tokens[TokenName.ACCENT_BRAND] == ColorToken(light='#FA573E', dark='#FF7A61')
    assert ui.tokens[TokenName.ON_BRAND] == ColorToken(light='#20262D', dark='#1B1F24')
    assert ui.tokens[TokenName.ACCENT_SOLID] == ColorToken(light='#C6331B', dark='#FF7A61')
    assert ui.tokens[TokenName.ACCENT_TEXT] == ColorToken(light='#C6331B', dark='#FF8975')
    assert ui.tokens[TokenName.SURFACE_RAISED] == ColorToken(light='#FFFFFF', dark='#1E2228')
    # Хром светлее холста: оболочка читается отдельной плоскостью.
    assert ui.tokens[TokenName.SURFACE_CHROME] == ColorToken(light='#F7F8FA', dark='#14171B')
    # Активный пункт навигации отделён от выделения текста и пузыря пользователя.
    assert ui.tokens[TokenName.NAV_ACTIVE_BG] != ui.tokens[TokenName.SELECTION_BG]
    assert ui.tokens[TokenName.NAV_ACTIVE_BG] != ui.tokens[TokenName.MESSAGE_USER_BG]
    assert ui.tokens[TokenName.SELECTION_BG] != ui.tokens[TokenName.MESSAGE_USER_BG]
    assert ui.tokens[TokenName.FOCUS_RING] != ui.tokens[TokenName.ACCENT_SOLID]


def test_defaults_hold_one_content_axis() -> None:
    """Колонка продукта одна: лента, композер и карточки делят `content_width`."""
    ui = UiConfig()

    assert ui.layout.content_width == '720px'
    assert ui.layout.chat_max_width == ui.layout.content_width
    assert ui.layout.composer_max_width == ui.layout.content_width
    assert ui.layout.welcome_max_width == ui.layout.content_width
    assert ui.layout.panel_width == ui.layout.content_width
    assert ui.layout.reading_width == ui.layout.content_width
    # Форма — осознанное исключение: поле не растягивается на всю колонку.
    assert ui.layout.form_width == '560px'
    assert ui.layout.workspace_max_width == '1280px'
    # Хром и отступы макета: шапка 64, рейл 224, боковой отступ 24.
    assert ui.layout.nav_width == '224px'
    assert ui.layout.header_height == '64px'
    assert ui.layout.page_padding == '24px'
    assert ui.layout.inspector_width == '320px'
    assert ui.layout.drawer_width == '18rem'
    assert ui.layout.drawer_padding == '0.75rem'


def test_shipped_toml_matches_code_defaults() -> None:
    """Файл в репозитории и умолчания модели не расходятся."""
    raw = tomllib.loads((_ROOT / 'config' / 'ui.toml').read_text(encoding='utf-8'))
    defaults = UiConfig()

    assert raw['schema_version'] == defaults.schema_version
    assert raw['brand'] == defaults.brand.model_dump()
    assert raw['theme'] == defaults.theme.model_dump()
    assert raw['layout'] == defaults.layout.model_dump()
    assert raw['sizes'] == defaults.sizes.model_dump()
    assert raw['icons'] == defaults.icons.model_dump()
    assert raw['borders'] == defaults.borders.model_dump()
    # У секции фокуса нет собственных значений: отступ удалён, ширина — в borders.
    assert 'focus' not in raw
    assert raw['layers'] == defaults.layers.model_dump()
    assert raw['motion'] == defaults.motion.model_dump()
    assert raw['radii'] == defaults.radii.model_dump()
    assert raw['typography'] == defaults.typography.model_dump()
    assert raw['spacing'] == defaults.spacing.model_dump()
    assert raw['shadows'] == defaults.shadows.model_dump()
    assert raw['datetime'] == defaults.datetime.model_dump()
    assert raw['components'] == defaults.components.model_dump()
    assert raw['default_palette'] == defaults.default_palette
    # Файл поставки несёт обе схемы: `coral` полная, `graphite` — отличия.
    assert set(raw['palettes']) == {'coral', 'graphite'}
    assert raw['palettes']['coral']['tokens'] == {
        name.value: token.as_reference() for name, token in defaults.tokens.items()
    }


def test_scale_defaults_hold_rendered_geometry() -> None:
    """Размерные секции держат те же значения, что были литералами в компонентах.

    Смена любого из них меняет плотность всех экранов сразу, поэтому числа
    закреплены здесь, а не повторены в ассертах компонентов.
    """
    ui = UiConfig()

    assert (ui.sizes.touch_min, ui.sizes.touch_compact, ui.sizes.row) == ('44px', '32px', '40px')
    assert ui.sizes.composer_height == '64px'
    assert (ui.icons.sm, ui.icons.md, ui.icons.lg, ui.icons.xl) == (14, 16, 18, 20)
    assert (ui.borders.hairline, ui.borders.focus, ui.borders.accent) == ('1px', '2px', '3px')
    assert ui.motion.easing.startswith('cubic-bezier(')


def test_component_defaults_hold_shared_block_geometry() -> None:
    """Геометрия общих блоков закреплена: смена меняет несколько экранов сразу."""
    ui = UiConfig()

    assert ui.components.icon_tile == '36px'
    assert (ui.components.empty_icon, ui.components.welcome_motif) == (32, 32)
    assert ui.components.tile_min_height == '7rem'
    assert ui.components.approvals_max_height == '40vh'
    assert ui.components.bubble_max_width == '90%'
    assert ui.components.composer_field_max_rows == 5
    assert ui.components.popover_width == '22rem'
    assert ui.components.inline_field_width == '150px'
    assert ui.components.template_field_width == '200px'
    assert ui.components.support_widget_width == '420px'
    assert ui.components.support_widget_height == '640px'


def test_datetime_defaults_match_server_short_style() -> None:
    """Короткая форма совпадает с серверной, title добавляет год и пояс."""
    ui = UiConfig()

    assert (ui.datetime.short_ru, ui.datetime.short_en) == ('DD.MM HH:mm', 'MMM D, HH:mm')
    assert ui.datetime.title == 'D MMMM YYYY, HH:mm [UTC]'


@pytest.mark.parametrize('value', ['DD.MM <b>', 'HH:mm; rm -rf', ''])
def test_invalid_moment_format_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Формат момента — токены и разделители, а не произвольная строка."""
    monkeypatch.setenv('SISYPHUS_UI_DATETIME__SHORT_RU', value)

    with pytest.raises(ValidationError):
        UiConfig()


def test_typography_has_a_wired_body_level() -> None:
    """Базовый кегль — `typography.body`, а не Radix `size='2'`."""
    assert 'body' in TypographySection.model_fields
    assert UiConfig().typography.body == '0.875rem'


def test_layer_order_is_monotonic() -> None:
    """Слои возрастают: header < sidebar < drawer < popover < critical."""
    layers = UiConfig().layers

    assert layers.header < layers.sidebar < layers.drawer < layers.popover < layers.critical


def test_layer_order_violation_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Слой выше следующего по имени ломает порядок наложения и падает."""
    monkeypatch.setenv('SISYPHUS_UI_LAYERS__DRAWER', '5')

    with pytest.raises((ValueError, ValidationError), match='порядок слоёв'):
        UiConfig()


def test_partial_toml_and_profile_overlay_merge(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Базовый partial TOML + профильный оверлей не требуют всех полей."""
    _write_config(
        tmp_path,
        '[theme]\naccent_color = "teal"\n\n[palettes.coral.tokens]\ntext_muted = "gray.8"\n',
    )
    _write_config(tmp_path, '[theme]\naccent_color = "indigo"\n', profile='prod')
    monkeypatch.setenv('APP_ENV', 'prod')

    ui = UiConfig()

    assert ui.theme.accent_color == 'indigo'
    assert ui.tokens[TokenName.TEXT_MUTED] == ColorToken(palette='gray', shade=8)
    # Незатронутые токены берутся из умолчаний, а не пропадают.
    assert ui.tokens[TokenName.TEXT_PRIMARY] == ColorToken(light='#293039', dark='#E9EBED')
    assert ui.layout.workspace_max_width == '1280px'


def test_env_nested_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """Вложенные env-ключи переопределяют секции через `__`."""
    monkeypatch.setenv('SISYPHUS_UI_THEME__ACCENT_COLOR', 'teal')
    monkeypatch.setenv('SISYPHUS_UI_LAYOUT__CHAT_MAX_WIDTH', '1000px')
    # Токены живут в схеме: путь начинается с имени палитры.
    monkeypatch.setenv('SISYPHUS_UI_PALETTES__CORAL__TOKENS__TEXT_PRIMARY', 'gray.11')

    ui = UiConfig()

    assert ui.theme.accent_color == 'teal'
    assert ui.layout.chat_max_width == '1000px'
    assert ui.tokens[TokenName.TEXT_PRIMARY] == ColorToken(palette='gray', shade=11)


def test_init_overrides_beat_env_and_toml(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Аргументы конструктора сильнее env и TOML."""
    _write_config(tmp_path, '[theme]\naccent_color = "teal"\n')
    monkeypatch.setenv('SISYPHUS_UI_THEME__ACCENT_COLOR', 'indigo')

    ui = UiConfig(theme=ThemeSection(accent_color='jade'))

    assert ui.theme.accent_color == 'jade'


def test_app_config_dir_is_base_for_relative_path(tmp_path: Path) -> None:
    """`APP_CONFIG_DIR` — база для `config/ui.toml`, а не сам каталог config."""
    _write_config(tmp_path, '[brand]\nname = "FromConfiguredDir"\n')

    assert UiConfig().brand.name == 'FromConfiguredDir'


def test_missing_config_falls_back_to_defaults(tmp_path: Path) -> None:
    """Отсутствие файла не ломает импорт: действуют умолчания модели."""
    assert not (tmp_path / 'config' / 'ui.toml').exists()

    assert UiConfig().brand.name == 'Sisyphus'


def test_unknown_root_section_rejected(tmp_path: Path) -> None:
    """Опечатка в имени секции TOML падает, а не игнорируется."""
    _write_config(tmp_path, '[them]\naccent_color = "teal"\n')

    with pytest.raises((ValueError, ValidationError), match='them'):
        UiConfig()


def test_unknown_nested_key_rejected(tmp_path: Path) -> None:
    """Неизвестный ключ внутри секции отклоняется строгой моделью."""
    _write_config(tmp_path, '[theme]\naccent_colour = "teal"\n')

    with pytest.raises(ValidationError):
        UiConfig()


@pytest.mark.parametrize(
    ('key', 'value'),
    [
        ('PALETTES__CORAL__TOKENS__TEXT_PRIMARY', 'gray.0'),
        ('PALETTES__CORAL__TOKENS__TEXT_PRIMARY', 'gray.13'),
        ('PALETTES__CORAL__TOKENS__TEXT_PRIMARY', 'teal.3'),
        ('PALETTES__CORAL__TOKENS__TEXT_PRIMARY', '#FFFFF'),
        ('PALETTES__CORAL__TOKENS__TEXT_PRIMARY', '#GGGGGG'),
        ('PALETTES__CORAL__TOKENS__TEXT_PRIMARY', '#FFFFFF@'),
        ('PALETTES__CORAL__TOKENS__TEXT_PRIMARY', '#FFFFFF@#FFFFF'),
        ('PALETTES__CORAL__TOKENS__TEXT_PRIMARY', '#FFFFFF@#GGGGGG'),
        ('PALETTES__CORAL__TOKENS__TEXT_PRIMARY', '#FFFFFF@#000000@#FFFFFF'),
        ('PALETTES__CORAL__TOKENS__TEXT_PRIMARY', 'rgb(1,2,3)'),
        ('PALETTES__CORAL__TOKENS__TEXT_PRIMARY', 'gray'),
        ('PALETTES__CORAL__TOKENS__TEXT_PRIMRY', 'gray.1'),
        ('PALETTES__CORAL__TOKENS__UNKNOWN_TOKEN', 'gray.1'),
    ],
)
def test_invalid_token_rejected(monkeypatch: pytest.MonkeyPatch, key: str, value: str) -> None:
    """Произвольные CSS-строки, пары и опечатки в именах токенов отклоняются."""
    monkeypatch.setenv(f'SISYPHUS_UI_{key}', value)

    with pytest.raises(ValidationError):
        UiConfig()


@pytest.mark.parametrize('value', ['#FA573E', '#fa573e', '#Fa573E'])
def test_hex_token_normalized(value: str) -> None:
    """HEX-токен принимается в любом регистре и хранится в верхнем."""
    token = ColorToken.model_validate(value)

    assert token.light == '#FA573E'
    assert token.dark is None
    assert token.is_radix is False
    assert token.as_reference() == '#FA573E'


@pytest.mark.parametrize('value', ['#FA573E@#FF7A61', '#fa573e@#ff7a61'])
def test_hex_pair_normalized(value: str) -> None:
    """Пара светлая@тёмная разбирается в два цвета и возвращается целиком."""
    token = ColorToken.model_validate(value)

    assert token.light == '#FA573E'
    assert token.dark == '#FF7A61'
    assert token.as_reference() == '#FA573E@#FF7A61'


def test_radix_token_round_trips() -> None:
    """Radix-ссылка остаётся переменной и возвращается в исходном виде."""
    token = ColorToken.model_validate('gray.12')

    assert token.is_radix is True
    assert token.light is None
    assert token.as_reference() == 'gray.12'


def test_mixed_token_form_rejected() -> None:
    """Нельзя одновременно сослаться на Radix и задать точный цвет."""
    with pytest.raises(ValidationError, match='одновременно'):
        ColorToken.model_validate({'palette': 'gray', 'shade': 12, 'light': '#FFFFFF'})


def test_dark_theme_requires_dark_half(monkeypatch: pytest.MonkeyPatch) -> None:
    """Точный цвет без тёмной половины падает на имени токена."""
    monkeypatch.setenv('SISYPHUS_UI_PALETTES__CORAL__TOKENS__TEXT_PRIMARY', '#FFFFFF')

    with pytest.raises((ValueError, ValidationError), match='text_primary'):
        UiConfig()


def test_light_only_theme_allows_single_hex(monkeypatch: pytest.MonkeyPatch) -> None:
    """При зафиксированной светлой теме одиночный HEX допустим."""
    monkeypatch.setenv('SISYPHUS_UI_THEME__APPEARANCE', 'light')
    monkeypatch.setenv('SISYPHUS_UI_THEME__DEFAULT_COLOR_MODE', 'light')
    monkeypatch.setenv('SISYPHUS_UI_PALETTES__CORAL__TOKENS__TEXT_PRIMARY', '#123456')

    ui = UiConfig()

    assert ui.tokens[TokenName.TEXT_PRIMARY] == ColorToken(light='#123456')


@pytest.mark.parametrize(
    'value',
    ['calc(100% - 1em)', 'url(https://example.com/x.css)', '10', '-1px', 'expression(alert(1))', '100'],
)
def test_invalid_css_length_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Геометрия принимает только число с единицей, а не произвольный CSS."""
    monkeypatch.setenv('SISYPHUS_UI_LAYOUT__CHAT_MAX_WIDTH', value)

    with pytest.raises(ValidationError):
        UiConfig()


@pytest.mark.parametrize(
    ('key', 'value'),
    [
        ('RADII__CARD', 'calc(1em + 2px)'),
        ('RADII__PILL', '-1px'),
        ('SPACING__GAP_MD', '1.5'),
        ('TYPOGRAPHY__DISPLAY', 'large'),
        ('SHADOWS__RAISED', 'box-shadow: 0 0 4px red'),
        ('SHADOWS__CARD', '0 1px 2px #000000'),
        ('SHADOWS__CARD', 'inset 0 0 1px rgba(0, 0, 0, 0.1)'),
    ],
)
def test_invalid_scale_values_rejected(monkeypatch: pytest.MonkeyPatch, key: str, value: str) -> None:
    """Шкалы принимают только число с единицей, а тень — фиксированную форму."""
    monkeypatch.setenv(f'SISYPHUS_UI_{key}', value)

    with pytest.raises(ValidationError):
        UiConfig()


@pytest.mark.parametrize('value', ['0.5', '5', '-1', 'too-much'])
def test_invalid_line_height_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Интерлиньяж остаётся в разумных пределах и обязан быть числом."""
    monkeypatch.setenv('SISYPHUS_UI_TYPOGRAPHY__LINE_HEIGHT', value)

    with pytest.raises(ValidationError):
        UiConfig()


@pytest.mark.parametrize(
    ('key', 'value'),
    [
        ('TYPOGRAPHY__EYEBROW_TRACKING', '0.1px'),
        ('TYPOGRAPHY__TITLE_TRACKING', '0.02'),
        ('TYPOGRAPHY__TITLE_LINE_HEIGHT', '0.5'),
        ('TYPOGRAPHY__HEADING_LINE_HEIGHT', 'too-much'),
        ('COMPONENTS__INLINE_FIELD_WIDTH', '150'),
        ('COMPONENTS__TEMPLATE_FIELD_WIDTH', '200em'),
        ('COMPONENTS__POPOVER_WIDTH', 'wide'),
        ('COMPONENTS__SUPPORT_WIDGET_HEIGHT', '640'),
    ],
)
def test_invalid_tracking_and_component_values_rejected(
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    value: str,
) -> None:
    """Трекинг — em-число, компактные поля — px, окно поддержки — CSS-длина."""
    monkeypatch.setenv(f'SISYPHUS_UI_{key}', value)

    with pytest.raises(ValidationError):
        UiConfig()


def test_invalid_markdown_font_size_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """Размер шрифта markdown — число с единицей, а не произвольная строка."""
    monkeypatch.setenv('SISYPHUS_UI_TYPOGRAPHY__MARKDOWN_FONT_SIZE', 'huge')

    with pytest.raises(ValidationError):
        UiConfig()


@pytest.mark.parametrize(
    ('key', 'value'),
    [
        ('SIZES__TOUCH_MIN', '44'),
        ('SIZES__TOUCH_MIN', '2em'),
        ('SIZES__ROW', 'calc(1px + 2px)'),
        ('BORDERS__HAIRLINE', '0.5rem'),
        ('BORDERS__FOCUS', '2'),
        ('FOCUS__OFFSET', '-2px'),
        ('LAYOUT__DRAWER_WIDTH', 'wide'),
    ],
)
def test_non_px_scale_value_rejected(monkeypatch: pytest.MonkeyPatch, key: str, value: str) -> None:
    """Размерные секции принимают только px: `em` плавал бы по кеглю наследника."""
    monkeypatch.setenv(f'SISYPHUS_UI_{key}', value)

    with pytest.raises(ValidationError):
        UiConfig()


@pytest.mark.parametrize('value', ['0', '100', '18px', 'large'])
def test_invalid_icon_size_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Размер глифа — целое число px в разумных пределах, а не строка с единицей."""
    monkeypatch.setenv('SISYPHUS_UI_ICONS__LG', value)

    with pytest.raises(ValidationError):
        UiConfig()


@pytest.mark.parametrize('value', ['fast', '1.5s', '300', '120ms ease'])
def test_invalid_motion_duration_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Длительность — целые миллисекунды; `s` и имена не принимаются."""
    monkeypatch.setenv('SISYPHUS_UI_MOTION__FAST', value)

    with pytest.raises(ValidationError):
        UiConfig()


@pytest.mark.parametrize(
    'value',
    ['ease-out 100ms', 'cubic-bezier(0.16, 1, 0.3)', 'steps(4, end)', 'var(--easing)'],
)
def test_invalid_motion_easing_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Кривая — именованная функция или полный `cubic-bezier` из четырёх чисел."""
    monkeypatch.setenv('SISYPHUS_UI_MOTION__EASING', value)

    with pytest.raises(ValidationError):
        UiConfig()


@pytest.mark.parametrize('value', ['linear', 'ease-in-out', 'cubic-bezier(0.16, 1, 0.3, 1)'])
def test_valid_motion_easing_accepted(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Именованная кривая и `cubic-bezier` проходят проверку."""
    monkeypatch.setenv('SISYPHUS_UI_MOTION__EASING', value)

    assert UiConfig().motion.easing == value


@pytest.mark.parametrize('field', ['accent_color', 'gray_color', 'radius', 'scaling', 'panel_background', 'appearance'])
def test_invalid_theme_enum_rejected(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    """Нативные props темы ограничены допустимыми значениями Radix."""
    monkeypatch.setenv(f'SISYPHUS_UI_THEME__{field.upper()}', 'not-a-value')

    with pytest.raises(ValidationError):
        UiConfig()


def test_brand_html_lang_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    """Язык документа должен быть BCP-47-подобным, а не произвольной строкой."""
    monkeypatch.setenv('SISYPHUS_UI_BRAND__HTML_LANG', 'russian language')

    with pytest.raises(ValidationError):
        UiConfig()


def test_brand_metadata_defaults() -> None:
    """Публичные метаданные бренда согласованы с `assets/` и парой тем."""
    brand = UiConfig().brand

    assert brand.short_description
    assert brand.og_image == '/og-default.png'
    assert brand.theme_color == '#F7F8FA@#14171B'
    assert brand.theme_color_light == '#F7F8FA'
    assert brand.theme_color_dark == '#14171B'
    assert brand.public_base_url == ''


@pytest.mark.parametrize('value', ['#FFFFFF', '#FFFFFF@', '#GGGGGG@#000000', 'FFFFFF@000000', '#FFF@#000'])
def test_invalid_theme_color_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """`theme-color` требует обе половины пары в формате #RRGGBB."""
    monkeypatch.setenv('SISYPHUS_UI_BRAND__THEME_COLOR', value)

    with pytest.raises(ValidationError):
        UiConfig()


@pytest.mark.parametrize('value', ['example.com', 'ftp://example.com', 'https://example.com/', 'https:///path'])
def test_invalid_public_base_url_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Публичный адрес — http(s) без завершающего слэша и без relative-пути."""
    monkeypatch.setenv('SISYPHUS_UI_BRAND__PUBLIC_BASE_URL', value)

    with pytest.raises(ValidationError):
        UiConfig()


@pytest.mark.parametrize('value', ['https://example.com', 'http://localhost:8913'])
def test_public_base_url_env_override(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Валидный адрес доходит до конфига без изменений."""
    monkeypatch.setenv('SISYPHUS_UI_BRAND__PUBLIC_BASE_URL', value)

    assert UiConfig().brand.public_base_url == value


@pytest.mark.parametrize('value', ['og.png', '../og.png', 'data:image/png;base64,AAAA'])
def test_invalid_og_image_rejected(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """Картинка OG — путь от корня сайта или http(s)-URL, а не произвольная схема."""
    monkeypatch.setenv('SISYPHUS_UI_BRAND__OG_IMAGE', value)

    with pytest.raises(ValidationError):
        UiConfig()


def test_safe_dump_has_no_secrets() -> None:
    """Дамп конфигурации пригоден для логов."""
    dumped: dict[str, Any] = UiConfig().safe_dump()

    assert dumped['brand']['name'] == 'Sisyphus'
    assert '***' not in str(dumped)


def test_default_palette_is_coral_and_complete() -> None:
    """Дефолты модели описывают полную схему `coral`: без файла UI не пустой."""
    ui = UiConfig()

    assert ui.default_palette == 'coral'
    assert list(ui.palettes) == ['coral']
    assert ui.tokens is ui.palettes['coral'].tokens
    assert set(ui.tokens) == set(TokenName)


def test_unknown_default_palette_is_rejected() -> None:
    """Активная схема обязана существовать: иначе UI остался бы без токенов."""
    with pytest.raises(ValidationError, match='default_palette'):
        UiConfig(default_palette='missing')


def test_palette_name_is_machine_readable() -> None:
    """Имя схемы — ключ конфига и значение выбора, поэтому только [a-z0-9_-]."""
    with pytest.raises(ValidationError, match='имя палитры'):
        UiConfig.model_validate({'default_palette': 'Coral Blue', 'palettes': {'Coral Blue': {'tokens': {}}}})


def test_partial_palette_inherits_defaults() -> None:
    """Новая схема задаёт только отличия, остальные роли берутся из дефолта."""
    ui = UiConfig.model_validate(
        {
            'default_palette': 'slate',
            'palettes': {'slate': {'tokens': {'text_primary': '#101418@#F2F4F7'}}},
        }
    )

    assert ui.tokens[TokenName.TEXT_PRIMARY] == ColorToken(light='#101418', dark='#F2F4F7')
    assert ui.tokens[TokenName.SURFACE_CARD] == UiConfig().tokens[TokenName.SURFACE_CARD]
