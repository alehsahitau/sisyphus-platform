"""Настройки оформления UI (`config/ui.toml`, префикс `SISYPHUS_UI_`).

Модель описывает данные и правила их проверки; Reflex здесь не импортируется.
Преобразование в `rx.theme`, CSS-переменные и props компонентов выполняют
адаптеры `src/ui_reflex/design/*` — инфраструктурный слой не зависит от UI
фреймворка.

Токены оформления задаются строкой `<палитра>.<оттенок Radix>` (например,
`"gray.12"`) либо точным бренд-цветом: `#RRGGBB` для одной темы или пара
`#RRGGBB@#RRGGBB` (светлая@тёмная). Произвольные CSS-строки не принимаются,
поэтому конфигурация не превращается в непроверяемый редактор стилей. Точный
цвет без тёмной половины допустим только при зафиксированной светлой теме:
иначе при переключении остались бы светлые поверхности.

Размеры живут отдельными секциями (`sizes`, `icons`, `borders`, `focus`,
`layers`, `motion`), а не в `tokens`: цветовой словарь закрыт по типу, а
значение размера проверяется своей шкалой. Секции с длиной принимают только
px — `em` зависел бы от кегля наследника.
"""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Annotated, Any, ClassVar, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection

__all__ = ['ColorToken', 'ThemeSection', 'TokenName', 'UiConfig']

#: Палитры Radix, которые используются токенами. Расширять по мере появления
#: реальных потребителей: контракт-тест сверяет их с `reflex` в тестах.
Palette = Literal['gray', 'accent', 'amber', 'green', 'red']

#: Оттенок Radix: 1..12.
Shade = Literal[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]

#: Допустимая CSS-длина: число с единицей, без calc()/var()/произвольных выражений.
CssLength = Annotated[str, StringConstraints(pattern=r'^(0|\d+(?:\.\d+)?)(?:px|em|rem|vh|vw|%)$')]

#: Размер и толщина только в px: `em` у геометрии зависел от кегля наследника и
#: давал разные пресс-таргеты у одного токена (тот же довод, что у `[radii]`).
PxLength = Annotated[str, StringConstraints(pattern=r'^\d+(?:\.\d+)?px$')]

#: Трекинг букв в em: разрядка следует за кеглем роли, а не за пикселями макета.
LetterSpacing = Annotated[str, StringConstraints(pattern=r'^-?\d+(?:\.\d+)?em$')]

#: Длительность перехода: миллисекунды целым числом, без `s`/`fast`/выражений.
CssDuration = Annotated[str, StringConstraints(pattern=r'^\d{2,4}ms$')]

#: Кривая анимации: именованная функция CSS или `cubic-bezier` с четырьмя
#: числами. `steps()` и произвольные выражения не принимаются.
_NAMED_EASING = r'(?:linear|ease|ease-in|ease-out|ease-in-out)'
_CUBIC_BEZIER = r'cubic-bezier\(-?\d(?:\.\d+)?(?:, -?\d(?:\.\d+)?){3}\)'
CssEasing = Annotated[str, StringConstraints(pattern=rf'^(?:{_NAMED_EASING}|{_CUBIC_BEZIER})$')]

#: Слой тени: смещение, размытие и цвет с альфой. Форма фиксирована, поэтому
#: конфиг остаётся проверяемым словарём, а не редактором стилей.
_SHADOW_LAYER = r'0 \d{1,3}px \d{1,3}px rgba\(\d{1,3}, \d{1,3}, \d{1,3}, 0?\.\d{1,2}\)'

#: CSS `box-shadow` из одного или двух слоёв.
CssShadow = Annotated[str, StringConstraints(pattern=rf'^{_SHADOW_LAYER}(, {_SHADOW_LAYER})*$')]

#: Формат moment: буквы, цифры, пробел и разделители токенов. Произвольное
#: выражение не принимается, иначе конфиг стал бы редактором дат.
MomentFormat = Annotated[str, StringConstraints(pattern=r'^[A-Za-z0-9 .,:\[\]/_-]+$', max_length=64)]

#: Явный бренд-цвет в формате `#RRGGBB` или парой `#RRGGBB@#RRGGBB`
#: (светлая тема@тёмная). Пара обязательна, когда тема переключается.
HexColor = Annotated[str, StringConstraints(pattern=r'^#[0-9A-F]{6}$')]

_HEX_TOKEN_RE = re.compile(r'^#([0-9A-Fa-f]{6})(?:@#([0-9A-Fa-f]{6}))?$')

#: Акцентные палитры `rx.theme` (полный список Radix Themes 3.x).
AccentColor = Literal[
    'tomato',
    'red',
    'ruby',
    'crimson',
    'pink',
    'plum',
    'purple',
    'violet',
    'iris',
    'indigo',
    'blue',
    'cyan',
    'teal',
    'jade',
    'green',
    'grass',
    'brown',
    'orange',
    'sky',
    'mint',
    'lime',
    'yellow',
    'amber',
    'gold',
    'bronze',
    'gray',
]


class TokenName(StrEnum):
    """Закрытый словарь семантических токенов.

    Имя токена — контракт между `config/ui.toml` и компонентами: опечатка
    отклоняется валидацией, а не превращается в пустой цвет в браузере.
    """

    TEXT_PRIMARY = 'text_primary'
    TEXT_SECONDARY = 'text_secondary'
    TEXT_MUTED = 'text_muted'
    TEXT_SUBTLE = 'text_subtle'
    # Placeholder поля ввода: Radix-серый не добирает AA на приподнятой
    # поверхности, поэтому у этой роли собственное значение.
    TEXT_PLACEHOLDER = 'text_placeholder'

    BORDER_DEFAULT = 'border_default'
    BORDER_STRONG = 'border_strong'
    FOCUS_RING = 'focus_ring'

    MESSAGE_USER_BG = 'message_user_bg'
    MESSAGE_ASSISTANT_BG = 'message_assistant_bg'
    SURFACE_MUTED_BG = 'surface_muted_bg'
    SURFACE_PANEL_BG = 'surface_panel_bg'
    SELECTION_BG = 'selection_bg'
    SELECTION_TEXT = 'selection_text'
    ACCENT_TEXT = 'accent_text'

    NOTICE_BG = 'notice_bg'
    NOTICE_SOFT_BG = 'notice_soft_bg'
    WARNING_TEXT = 'warning_text'

    DIFF_ADDED_BG = 'diff_added_bg'
    DIFF_REMOVED_BG = 'diff_removed_bg'
    DANGER_TEXT = 'danger_text'

    # Поверхности и слои: держат иерархию фона без теней.
    SURFACE_PAGE = 'surface_page'
    SURFACE_CARD = 'surface_card'
    SURFACE_SUNKEN = 'surface_sunken'
    # Приподнятая поверхность контрола: светлее карточки в тёмной теме.
    SURFACE_RAISED = 'surface_raised'
    # Хром оболочки (шапка, рейл, drawer): отдельная роль от hover-заливки и
    # колодцев, иначе оболочка и заливка совпадают по тону.
    SURFACE_CHROME = 'surface_chrome'
    # Активный пункт навигации: заливка, не совпадающая ни с выделением текста,
    # ни с пузырём пользователя, и свой текст поверх неё.
    NAV_ACTIVE_BG = 'nav_active_bg'
    NAV_ACTIVE_TEXT = 'nav_active_text'

    # Границы контролов отделены от декоративных разделителей: только граница
    # контрола обязана добирать 3:1 и остаётся единственным признаком поля.
    BORDER_CONTROL = 'border_control'

    # Бренд-знак и действие разделены: точный коралл знака проходит только как
    # графика, а текст на нём читается через `on_brand`; ссылки и заливка
    # действия — отдельные токены с AA как у текста.
    ACCENT_BRAND = 'accent_brand'
    ON_BRAND = 'on_brand'
    ACCENT_SOLID = 'accent_solid'
    ACCENT_SOLID_HOVER = 'accent_solid_hover'
    ACCENT_SUBTLE_BG = 'accent_subtle_bg'
    ACCENT_SUBTLE_BORDER = 'accent_subtle_border'
    ON_ACCENT = 'on_accent'
    ON_DANGER = 'on_danger'
    DANGER_SOLID = 'danger_solid'
    DANGER_SOLID_HOVER = 'danger_solid_hover'

    SUCCESS_BG = 'success_bg'
    SUCCESS_TEXT = 'success_text'
    SUCCESS_SOLID = 'success_solid'
    SUCCESS_SOLID_HOVER = 'success_solid_hover'
    ON_SUCCESS = 'on_success'
    DANGER_BG = 'danger_bg'
    DIFF_ADDED_TEXT = 'diff_added_text'
    DIFF_REMOVED_TEXT = 'diff_removed_text'

    # Плюс/минус и цифры: фон и текст пары неразлучны, иначе зелёный и красный
    # неразличимы в градациях серого.
    KPI_UP_BG = 'kpi_up_bg'
    KPI_UP_TEXT = 'kpi_up_text'
    KPI_DOWN_BG = 'kpi_down_bg'
    KPI_DOWN_TEXT = 'kpi_down_text'
    HIGHLIGHT_BG = 'highlight_bg'
    HIGHLIGHT_TEXT = 'highlight_text'


class ColorToken(BaseModel):
    """Цвет токена: ссылка на шкалу Radix либо явный бренд-цвет.

    В TOML/env задаётся одной из строк:

    * ``"gray.12"`` — палитра и оттенок Radix; значение следует за светлой и
      тёмной темой само;
    * ``"#FA573E"`` — точный цвет бренда; допустим только в светлой теме, иначе
      в тёмной остались бы светлые поверхности.

    Произвольный CSS (`rgb()`, `var()`, `calc()`) не принимается: конфигурация
    остаётся проверяемой, а не редактором стилей.
    """

    model_config = ConfigDict(frozen=True, extra='forbid')

    palette: Palette | None = None
    shade: Shade | None = None
    light: HexColor | None = None
    dark: HexColor | None = None

    @model_validator(mode='before')
    @classmethod
    def _parse_reference(cls, value: Any) -> Any:
        """Разобрать строку токена перед типовой валидацией.

        Args:
            value: Значение из TOML/env или уже разобранный словарь.

        Returns:
            Словарь с полями `palette`/`shade` либо `light`/`dark`.

        Raises:
            ValueError: Строка не соответствует ни HEX-паре, ни `палитра.оттенок`.
        """
        if not isinstance(value, str):
            return value
        if value.startswith('#'):
            match = _HEX_TOKEN_RE.match(value)
            if match is None:
                raise ValueError(f"HEX-токен должен иметь вид '#RRGGBB' или '#RRGGBB@#RRGGBB', получено {value!r}")
            light, dark = match.group(1), match.group(2)
            return {'light': f'#{light.upper()}', 'dark': f'#{dark.upper()}' if dark else None}
        palette, separator, shade = value.partition('.')
        if not separator:
            raise ValueError(f"токен должен иметь вид '<палитра>.<оттенок>' или '#RRGGBB@#RRGGBB', получено {value!r}")
        try:
            shade_value = int(shade)
        except ValueError as exc:
            raise ValueError(f'оттенок токена должен быть числом, получено {value!r}') from exc
        return {'palette': palette.strip(), 'shade': shade_value}

    @model_validator(mode='after')
    def _check_single_form(self) -> ColorToken:
        """Оставить ровно одну форму: Radix-ссылка или HEX-пара.

        Raises:
            ValueError: Форма неполная или смешаны обе.
        """
        radix_parts = (self.palette is not None, self.shade is not None)
        if radix_parts[0] != radix_parts[1]:
            raise ValueError('Radix-токен требует и палитру, и оттенок')
        if all(radix_parts) and (self.light is not None or self.dark is not None):
            raise ValueError('токен не может быть одновременно Radix-ссылкой и HEX')
        if not any(radix_parts) and self.light is None:
            raise ValueError("HEX-токен требует значение вида '#RRGGBB'")
        if self.dark is not None and self.light is None:
            raise ValueError('тёмное значение задаётся только вместе со светлым')
        return self

    @property
    def is_radix(self) -> bool:
        """Токен ссылается на шкалу Radix, а не задаёт точный цвет."""
        return self.palette is not None

    def as_reference(self) -> str:
        """Вернуть строку в том же виде, в каком она задаётся в конфиге."""
        if self.palette is None:
            if self.dark is None:
                return str(self.light)
            return f'{self.light}@{self.dark}'
        return f'{self.palette}.{self.shade}'


class BrandSection(ConfigSection):
    """Имя продукта, язык документа и публичные метаданные.

    `theme_color` — цвет панели браузера парой ``#RRGGBB@#RRGGBB``
    (светлая@тёмная): у meta-тега свой потребитель, поэтому значение не
    выводится из `tokens.surface_muted_bg`, который может быть Radix-ссылкой.
    `public_base_url` включает canonical и `og:url`; пустое значение оставляет
    ссылки относительными, что приемлемо для локального стенда.
    """

    name: str = Field(default='Sisyphus', min_length=1, max_length=64)
    html_lang: str = Field(default='ru', pattern=r'^[a-z]{2}(-[A-Za-z]{2,8})?$')
    #: Короткое описание продукта для meta description и OG на служебных страницах.
    short_description: str = Field(
        default='Личное рабочее пространство с ассистентом: задачи, память и подтверждаемые действия.',
        min_length=1,
        max_length=200,
    )
    #: Одна OG-карточка продукта: путь от корня сайта либо абсолютный URL.
    og_image: str = Field(default='/og-default.png', min_length=1, max_length=256)
    #: Цвет панели браузера: светлая@тёмная, обе половины обязательны.
    theme_color: str = '#F7F8FA@#14171B'
    #: Публичный адрес стенда для canonical/og:url; пусто — теги не рендерятся.
    public_base_url: str = ''

    @field_validator('theme_color')
    @classmethod
    def _validate_theme_color(cls, value: str) -> str:
        """Проверить, что цвет задан парой и нормализован в верхний регистр.

        Args:
            value: Значение из TOML/env.

        Returns:
            Пара `#RRGGBB@#RRGGBB` в верхнем регистре.

        Raises:
            ValueError: Отсутствует тёмная половина или формат не HEX.
        """
        match = _HEX_TOKEN_RE.match(value)
        if match is None or match.group(2) is None:
            raise ValueError("theme_color должен иметь вид '#RRGGBB@#RRGGBB', обе половины обязательны")
        return f'#{match.group(1).upper()}@#{match.group(2).upper()}'

    @field_validator('og_image')
    @classmethod
    def _validate_og_image(cls, value: str) -> str:
        """Проверить, что картинка задана путём от корня или URL.

        Args:
            value: Значение из TOML/env.

        Returns:
            Исходное значение.

        Raises:
            ValueError: Путь относительный или схема не http(s).
        """
        if not value.startswith('/') and not value.startswith(('http://', 'https://')):
            raise ValueError("og_image должен начинаться с '/' или быть http(s)-URL")
        return value

    @field_validator('public_base_url')
    @classmethod
    def _validate_public_base_url(cls, value: str) -> str:
        """Проверить публичный адрес без завершающего слэша.

        Args:
            value: Значение из TOML/env; пустая строка допустима.

        Returns:
            Исходное значение.

        Raises:
            ValueError: Схема не http(s), нет хоста или есть хвостовой слэш/query/fragment.
        """
        if not value:
            return ''
        parts = urlsplit(value)
        if (
            parts.scheme not in {'http', 'https'}
            or not parts.netloc
            or value.endswith('/')
            or parts.query
            or parts.fragment
        ):
            raise ValueError("public_base_url должен быть http(s)-адресом без завершающего '/'")
        return value

    @property
    def theme_color_light(self) -> str:
        """Светлая половина `theme_color` для `media="(prefers-color-scheme: light)"`."""
        return self.theme_color.split('@', 1)[0]

    @property
    def theme_color_dark(self) -> str:
        """Тёмная половина `theme_color` для `media="(prefers-color-scheme: dark)"`."""
        return self.theme_color.split('@', 1)[1]


class ThemeSection(ConfigSection):
    """Нативные props `rx.theme` и режим цвета по умолчанию.

    Тёмная тема описана парами токенов. `appearance = "inherit"` позволяет
    классу `.dark` на корне переключать и Radix-палитру, и бренд-цвета.
    """

    accent_color: AccentColor = 'tomato'
    gray_color: Literal['gray', 'mauve', 'slate', 'sage', 'olive', 'sand', 'auto'] = 'slate'
    radius: Literal['none', 'small', 'medium', 'large', 'full'] = 'large'
    scaling: Literal['90%', '95%', '100%', '105%', '110%'] = '100%'
    panel_background: Literal['solid', 'translucent'] = 'solid'
    #: Radix-фон выключен: холст красит `surface_page`, иначе gray-1 Radix
    #: перекрывает роль страницы и карточка не отличается от неё.
    has_background: bool = False
    appearance: Literal['inherit', 'light', 'dark'] = 'inherit'
    default_color_mode: Literal['system', 'light', 'dark'] = 'system'


class LayoutSection(ConfigSection):
    """Геометрия shell workspace и чата."""

    chat_sidebar_width: CssLength = '260px'
    chat_sidebar_min_width: CssLength = '220px'
    nav_width: CssLength = '224px'
    docs_nav_width: CssLength = '260px'
    docs_nav_min_width: CssLength = '220px'
    nav_collapsed_width: CssLength = '3.5rem'
    header_height: CssLength = '64px'
    #: Единая колонка продукта: лента чата, композер, карточки разделов и
    #: пустые состояния центрируются по одной оси. Ширины ниже выводятся из неё.
    content_width: CssLength = '720px'
    chat_max_width: CssLength = '720px'
    #: Предел рабочей области: full-bleed зоны (diff, таблицы) шире колонки.
    workspace_max_width: CssLength = '1280px'
    #: Боковой отступ рабочей области вокруг колонки.
    page_padding: CssLength = '24px'
    #: Правая панель контекста: статична на широком экране, ниже предела — шторка.
    inspector_width: CssLength = '320px'
    messages_height: CssLength = '55vh'
    auth_card_width: CssLength = '360px'
    auth_min_height: CssLength = '80vh'
    #: Композер и welcome стоят в той же колонке, что и лента.
    composer_max_width: CssLength = '720px'
    welcome_max_width: CssLength = '720px'
    #: Ширина колонки формы: поле не растягивается на всю область — осознанное
    #: исключение из `content_width` для плотных форм.
    form_width: CssLength = '560px'
    #: Ширина панели-карточки: пустые состояния, профиль и карточки разделов.
    panel_width: CssLength = '720px'
    #: Ширина колонки прозы: справка и вводные тексты разделов.
    reading_width: CssLength = '720px'
    #: Ширина выезжающей шторки: история чата и мобильное меню.
    drawer_width: CssLength = '18rem'
    #: Внутренний отступ шторок: история, инспектор и мобильное меню.
    drawer_padding: CssLength = '0.75rem'


class SizesSection(ConfigSection):
    """Площадь клика и высота плотной строки — шкала плотности интерфейса.

    `touch_min` — норма доступности для одиночного действия (норма 44 px),
    `touch_compact` — плотная строка списка, `row` — пункт меню и шаг действия:
    текст 14 px и воздух вокруг него.
    """

    touch_min: PxLength = '44px'
    touch_compact: PxLength = '32px'
    row: PxLength = '40px'
    #: Минимальная высота композера: одна строка поля плюс кнопка действия.
    composer_height: PxLength = '64px'


class IconsSection(ConfigSection):
    """Размеры глифов `rx.icon(size=...)`: целые px без единиц измерения.

    `sm` — метка внутри строки, `md` — действие в строке, `lg` — пункт меню и
    кнопка шапки, `xl` — знак бренда и мобильное меню.
    """

    sm: int = Field(default=14, ge=10, le=32)
    md: int = Field(default=16, ge=10, le=32)
    lg: int = Field(default=18, ge=10, le=32)
    xl: int = Field(default=20, ge=10, le=32)


class BordersSection(ConfigSection):
    """Толщина границ; цвет приходит из токенов `border_*`.

    `hairline` — разделитель и рамка карточки (волосок на экране 1.5×),
    `focus` — ширина кольца keyboard-focus, `accent` — акцентная полоса diff,
    notice и blockquote.
    """

    hairline: PxLength = '1px'
    focus: PxLength = '2px'
    accent: PxLength = '3px'


class FocusSection(ConfigSection):
    """Секция кольца keyboard-focus без собственных значений.

    Обводка фокуса отключена продуктовым решением, а ширина кольца задаётся
    `borders.focus`. Отступ `offset` удалён как мёртвая настройка; атрибут
    `UiConfig.focus` сохранён, потому что адаптер `design.layout` реэкспортирует
    его как `FOCUS`.
    """


class LayersSection(ConfigSection):
    """Порядок наложения: больше — выше, и это отношение само по себе инвариант.

    `header` — липкая шапка, `sidebar` — рейл разделов, `drawer` — шторка с
    подложкой, `popover` — меню профиля, `critical` — skip-link: он обязан быть
    выше любого слоя, иначе перевод фокуса уводит под панель.
    """

    header: int = Field(default=10, ge=0, le=2000)
    sidebar: int = Field(default=20, ge=0, le=2000)
    drawer: int = Field(default=30, ge=0, le=2000)
    popover: int = Field(default=100, ge=0, le=2000)
    critical: int = Field(default=1000, ge=0, le=2000)


class MotionSection(ConfigSection):
    """Длительности переходов и одна кривая на приложение.

    `fast` — отклик hover, `base` — анимация панели, `slow` — вход стартового
    экрана и предел 400 ms: дольше переход попал бы в снимок кадра.
    """

    fast: CssDuration = '120ms'
    base: CssDuration = '180ms'
    slow: CssDuration = '400ms'
    easing: CssEasing = 'cubic-bezier(0.16, 1, 0.3, 1)'


class RadiiSection(ConfigSection):
    """Радиусы собственных поверхностей (Radix управляется через `theme.radius`).

    Шкала в px: `em` зависел от кегля наследника, из-за чего один и тот же
    токен давал разные радиусы. `pill` — только круглые таргеты (кнопка
    отправки, аватар), бейджи получают `control`, остальные роли — по размеру
    поверхности.
    """

    control: CssLength = '8px'
    surface: CssLength = '8px'
    card: CssLength = '16px'
    panel: CssLength = '24px'
    compact: CssLength = '4px'
    pill: CssLength = '999px'


class TypographySection(ConfigSection):
    """Кегли собственных поверхностей и размеры markdown-ответов.

    Шкала кеглей — в rem. `body` — базовый UI, `display` — заголовок экрана,
    `hero` — стартовый заголовок, `lead` — подзаголовок и заголовок карточки,
    `body_sm` — пункт меню и компактные строки, `meta` — метаданные, `micro` —
    только хоткеи. Ответ ассистента читается отдельной парой
    `markdown_font_size`/`markdown_line_height`: плотный интерфейс не задаёт
    ритм длинному тексту. Трекинг надзаголовков и интерлиньяж заголовков
    заданы здесь же. Гарнитура задаётся `design.fonts.FONT_SANS` — стеком
    с кириллицей.
    """

    body: CssLength = '0.875rem'
    display: CssLength = '2.25rem'
    hero: CssLength = '2.75rem'
    lead: CssLength = '0.9375rem'
    body_sm: CssLength = '0.8125rem'
    meta: CssLength = '0.75rem'
    micro: CssLength = '0.6875rem'
    markdown_font_size: CssLength = '0.9375rem'
    #: Трекинг капса-надзаголовка и заголовка экрана в em.
    eyebrow_tracking: LetterSpacing = '0.1em'
    title_tracking: LetterSpacing = '-0.02em'
    line_height: float = Field(default=1.6, gt=0.8, le=3.0)
    markdown_line_height: float = Field(default=1.75, gt=0.8, le=3.0)
    #: Интерлиньяж `h1` экрана и секционного заголовка: плотнее основного текста.
    title_line_height: float = Field(default=1.2, gt=0.8, le=3.0)
    heading_line_height: float = Field(default=1.3, gt=0.8, le=3.0)
    paragraph_spacing: CssLength = '0.6em'
    code_font_size: CssLength = '0.875em'


class SpacingSection(ConfigSection):
    """Сетка внутренних отступов собственных поверхностей (кратна 4 px)."""

    gap_xs: CssLength = '4px'
    gap_sm: CssLength = '8px'
    gap_md: CssLength = '16px'
    gap_lg: CssLength = '24px'


class ShadowsSection(ConfigSection):
    """Возвышение поверхностей: одна тень у приподнятого слоя, без блюра.

    Тень — это `box-shadow`, а не цвет, поэтому её нельзя выразить токеном
    `ColorToken`. Значение проверяется по форме и объявляется переменной
    `--sis-shadow-*`; в тёмной теме глубину даёт лестница тонов, а тень лишь
    поддерживает границу.
    """

    card: CssShadow = '0 1px 2px rgba(16, 20, 28, 0.03)'
    raised: CssShadow = '0 12px 36px rgba(39, 49, 62, 0.04)'


class DatetimeSection(ConfigSection):
    """Форматы дат для клиентского `rx.moment`.

    Локали — отдельные поля, а не словарь: ветки `rx.cond` в компоненте
    литеральные (динамическая локаль тянет в бандл все локали moment), поэтому
    новый язык добавляется полем здесь и веткой в компоненте, а не ключом,
    которому нечего рендерить. Значение остаётся литералом на этапе сборки:
    `Var` в `format` сломал бы тот же инвариант бандла.

    `short_*` повторяет серверный `format_short_datetime`, `title` — полное
    значение для подсказки: год и пояс, которых нет в короткой форме.
    """

    short_ru: MomentFormat = 'DD.MM HH:mm'
    short_en: MomentFormat = 'MMM D, HH:mm'
    title: MomentFormat = 'D MMMM YYYY, HH:mm [UTC]'


class ComponentsSection(ConfigSection):
    """Геометрия общих блоков, повторяющаяся больше одного раза.

    Здесь только значения, у которых несколько потребителей и есть продуктовое
    решение за числом. Одноразовые ширины полей и вёрстка конкретного экрана
    остаются в коде: переносить их сюда значило бы завести второй язык вёрстки.
    """

    #: Плитка-иконка строки списка: «Продолжить работу» и статус концепта.
    icon_tile: PxLength = '36px'
    #: Знак пустого состояния: заметно, но не громче заголовка раздела.
    empty_icon: int = Field(default=32, ge=16, le=64)
    #: Знак продукта на стартовом экране чата: глиф без плитки.
    welcome_motif: int = Field(default=32, ge=16, le=64)
    #: Высота плитки-сценария на «Сегодня».
    tile_min_height: CssLength = '7rem'
    #: Предел высоты дока решений над композером.
    approvals_max_height: CssLength = '40vh'
    #: Ширина реплики пользователя в ленте чата.
    bubble_max_width: CssLength = '90%'
    #: Предел роста поля ввода в строках: шестая строка включает прокрутку,
    #: поэтому высота считается от реального line-height в браузере, а не в rem.
    composer_field_max_rows: int = Field(default=5, ge=2, le=12)
    #: Ширина поповеров контекста и уведомлений: длинные названия переносятся.
    popover_width: CssLength = '22rem'
    #: Поля версии/формата и сравнения версий: плотная форма в одну строку.
    inline_field_width: PxLength = '150px'
    #: Селект шаблона документа: шире узкого поля, но не на всю колонку.
    template_field_width: PxLength = '200px'
    #: Окно поддержки на широком экране; на узком — вьюпорт за вычетом полей.
    support_widget_width: CssLength = '420px'
    support_widget_height: CssLength = '640px'


#: Токены по умолчанию: коралловый бренд-акцент и холодные нейтрали; Radix-ссылка
#: остаётся только там, где значение следует за оттенком темы.
#: Имя схемы: ключ TOML-секции и значение выбора пользователя.
_PALETTE_NAME = re.compile(r'[a-z][a-z0-9_-]*')

_DEFAULT_TOKEN_REFS: dict[TokenName, str] = {
    TokenName.TEXT_PRIMARY: '#293039@#E9EBED',
    TokenName.TEXT_SECONDARY: '#48505A@#C3C9D1',
    TokenName.TEXT_MUTED: '#5F6873@#A5ADB8',
    TokenName.TEXT_SUBTLE: '#626B76@#98A2AE',
    TokenName.TEXT_PLACEHOLDER: '#6B7280@#9BA3AC',
    TokenName.BORDER_DEFAULT: '#E2E6EB@#30363F',
    TokenName.BORDER_STRONG: '#7A828B@#7A828B',
    TokenName.BORDER_CONTROL: '#7A828B@#7B8593',
    TokenName.FOCUS_RING: '#3E4552@#C3CAD4',
    TokenName.MESSAGE_USER_BG: '#E9EDF4@#20262E',
    TokenName.MESSAGE_ASSISTANT_BG: '#FFFFFF@#171A1F',
    TokenName.SURFACE_MUTED_BG: '#EDF0F4@#20252C',
    TokenName.SURFACE_PANEL_BG: 'gray.1',
    TokenName.SURFACE_PAGE: '#F3F5F8@#0B0D10',
    TokenName.SURFACE_CARD: '#FFFFFF@#171A1F',
    TokenName.SURFACE_SUNKEN: '#EDF0F4@#0F1215',
    TokenName.SURFACE_RAISED: '#FFFFFF@#1E2228',
    TokenName.SURFACE_CHROME: '#F7F8FA@#14171B',
    TokenName.NAV_ACTIVE_BG: '#FFF1ED@#3A2019',
    TokenName.NAV_ACTIVE_TEXT: '#C6331B@#FF8975',
    TokenName.SELECTION_BG: '#DCE3EC@#2B3139',
    TokenName.SELECTION_TEXT: '#293039@#E9EBED',
    TokenName.ACCENT_TEXT: '#C6331B@#FF8975',
    # Бренд-знак и действие — разные роли: знак держит 3:1 как графика, а текст
    # и заливка действия проходят AA; текст на знаке читается через `on_brand`.
    TokenName.ACCENT_BRAND: '#FA573E@#FF7A61',
    TokenName.ON_BRAND: '#20262D@#1B1F24',
    TokenName.ACCENT_SOLID: '#C6331B@#FF7A61',
    TokenName.ACCENT_SOLID_HOVER: '#A82A15@#FF9480',
    TokenName.ACCENT_SUBTLE_BG: '#FFF1ED@#3A2019',
    TokenName.ACCENT_SUBTLE_BORDER: '#F2C6BB@#995B49',
    TokenName.ON_ACCENT: '#FFFFFF@#1B1F24',
    TokenName.ON_DANGER: '#FFFFFF@#1B1F24',
    TokenName.DANGER_SOLID: '#A7241B@#FFAAA3',
    TokenName.DANGER_SOLID_HOVER: '#8F1D15@#FFBDB8',
    TokenName.NOTICE_BG: '#FFF4D6@#3A2C12',
    TokenName.NOTICE_SOFT_BG: '#FFFAEB@#2F2410',
    TokenName.WARNING_TEXT: '#865000@#F3C477',
    TokenName.SUCCESS_BG: '#EDF6EF@#1D2C22',
    TokenName.SUCCESS_TEXT: '#286A43@#94D5A6',
    TokenName.SUCCESS_SOLID: '#286A43@#94D5A6',
    TokenName.SUCCESS_SOLID_HOVER: '#1F5A37@#A6E4B7',
    TokenName.ON_SUCCESS: '#FFFFFF@#1B1F24',
    TokenName.DANGER_BG: '#FDECEA@#2E1D1C',
    TokenName.DIFF_ADDED_BG: '#EDF6EF@#1D2C22',
    TokenName.DIFF_REMOVED_BG: '#FDECEA@#2E1D1C',
    TokenName.DIFF_ADDED_TEXT: '#286A43@#94D5A6',
    TokenName.DIFF_REMOVED_TEXT: '#A7241B@#FFAAA3',
    TokenName.KPI_UP_BG: '#EDF6EF@#1D2C22',
    TokenName.KPI_UP_TEXT: '#286A43@#94D5A6',
    TokenName.KPI_DOWN_BG: '#FDECEA@#2E1D1C',
    TokenName.KPI_DOWN_TEXT: '#A7241B@#FFAAA3',
    TokenName.HIGHLIGHT_BG: '#FFDD2D@#FFDD2D',
    TokenName.HIGHLIGHT_TEXT: '#293039@#293039',
    TokenName.DANGER_TEXT: '#A7241B@#FFAAA3',
}


def _default_tokens() -> dict[TokenName, ColorToken]:
    """Собрать токены, воспроизводящие текущий вид приложения.

    Значения дублируют `config/ui.toml` намеренно: конфиг — override, но
    импорт UI не должен падать, если файл не найден (тесты, другой cwd).
    Тест сверяет оба источника.
    """
    return {name: ColorToken.model_validate(reference) for name, reference in _DEFAULT_TOKEN_REFS.items()}


class PaletteSection(ConfigSection):
    """Цветовая схема продукта: полный набор семантических токенов под именем.

    Схема — единица выбора: компоненты говорят ролями, а какая роль каким
    цветом покрашена, решает активная палитра. Полнота набора проверяется
    слиянием с дефолтами, поэтому новая схема может задать только отличия.

    `accent_color`/`gray_color` переопределяют Radix-палитру на время схемы:
    токены задают роли, а soft-варианты, аватары и внутренние фокус-стили Radix
    берут оттенок из своей шкалы. Без этого в синей схеме остались бы коралловые
    мягкие кнопки и кольца Radix.
    """

    tokens: dict[TokenName, ColorToken] = Field(default_factory=_default_tokens)
    accent_color: AccentColor | None = None
    gray_color: Literal['gray', 'mauve', 'slate', 'sage', 'olive', 'sand', 'auto'] | None = None


def _default_palettes() -> dict[str, PaletteSection]:
    """Поставка: одна схема `coral` — текущая палитра продукта."""
    return {'coral': PaletteSection()}


class UiConfig(BaseAppConfig):
    """Презентационная конфигурация UI.

    Состав намеренно узкий: только значения, у которых есть владелец, сценарий
    изменения и потребитель. Event handlers, права доступа и бизнес-правила
    остаются кодом.
    """

    model_config = BaseAppConfig.build_config(env_prefix='SISYPHUS_UI_')
    config_files: ClassVar[tuple[str, ...]] = ('config/ui.toml',)

    schema_version: Literal[1] = 1
    brand: BrandSection = Field(default_factory=BrandSection)
    theme: ThemeSection = Field(default_factory=ThemeSection)
    layout: LayoutSection = Field(default_factory=LayoutSection)
    sizes: SizesSection = Field(default_factory=SizesSection)
    icons: IconsSection = Field(default_factory=IconsSection)
    borders: BordersSection = Field(default_factory=BordersSection)
    focus: FocusSection = Field(default_factory=FocusSection)
    layers: LayersSection = Field(default_factory=LayersSection)
    motion: MotionSection = Field(default_factory=MotionSection)
    radii: RadiiSection = Field(default_factory=RadiiSection)
    typography: TypographySection = Field(default_factory=TypographySection)
    spacing: SpacingSection = Field(default_factory=SpacingSection)
    shadows: ShadowsSection = Field(default_factory=ShadowsSection)
    datetime: DatetimeSection = Field(default_factory=DatetimeSection)
    components: ComponentsSection = Field(default_factory=ComponentsSection)
    default_palette: str = 'coral'
    palettes: dict[str, PaletteSection] = Field(default_factory=_default_palettes)

    @property
    def accent_color(self) -> AccentColor:
        """Radix-палитра акцента: схема может переопределить тему."""
        return self.palettes[self.default_palette].accent_color or self.theme.accent_color

    @property
    def gray_color(self) -> Literal['gray', 'mauve', 'slate', 'sage', 'olive', 'sand', 'auto']:
        """Radix-палитра нейтралей: схема может переопределить тему."""
        return self.palettes[self.default_palette].gray_color or self.theme.gray_color

    @property
    def tokens(self) -> dict[TokenName, ColorToken]:
        """Токены активной схемы: остальной код читает только их.

        Raises:
            KeyError: `default_palette` указывает на отсутствующую схему;
                это отсекается `check_invariants` при загрузке.
        """
        return self.palettes[self.default_palette].tokens

    @model_validator(mode='before')
    @classmethod
    def _merge_token_overrides(cls, data: Any) -> Any:
        """Дополнить частичную схему значениями по умолчанию.

        TOML-профиль или env могут переопределить отдельные токены: pydantic
        заменяет словарь целиком, поэтому без слияния частичная схема требовала
        бы перечислять все значения. Неизвестное имя по-прежнему отклоняется
        типом ключа.

        Args:
            data: Сырые значения источников до типовой валидации.

        Returns:
            Данные с полным набором токенов в каждой схеме либо исходное значение.
        """
        if not isinstance(data, dict):
            return data
        palettes = data.get('palettes')
        if isinstance(palettes, dict) and palettes:
            merged: dict[str, Any] = {}
            for name, palette in palettes.items():
                if not isinstance(palette, dict):
                    merged[name] = palette
                    continue
                overrides = palette.get('tokens')
                tokens = (
                    {**_DEFAULT_TOKEN_REFS, **overrides} if isinstance(overrides, dict) else dict(_DEFAULT_TOKEN_REFS)
                )
                merged[name] = {**palette, 'tokens': tokens}
            return {**data, 'palettes': merged}
        return data

    def check_invariants(self) -> None:
        """Проверить формат TOML и кросс-полевые инварианты.

        Формат значений уже ограничен типами секций; здесь остаются проверка
        разметки файла, порядок слоёв наложения и связь между темой и цветами
        токенов.

        Raises:
            ValueError: Нарушен порядок слоёв или точный HEX задан без тёмной
                половины при переключаемой теме.
        """
        self._check_layer_order()
        self._check_palettes()
        dark_capable = self.theme.appearance != 'light' or self.theme.default_color_mode != 'light'
        if not dark_capable:
            return
        for palette_name, palette in self.palettes.items():
            for name, token in palette.tokens.items():
                if token.is_radix:
                    continue
                if token.dark is None:
                    raise ValueError(
                        f'палитра {palette_name}, токен {name.value}: для переключаемой темы '
                        f'нужна пара "#светлый@#тёмный", получено только {token.light}'
                    )

    def _check_palettes(self) -> None:
        """Проверить набор схем: активная существует, имена — машинные.

        Raises:
            ValueError: Активной схемы нет в наборе или имя не годится для
                ключа конфига и выбора пользователя.
        """
        if self.default_palette not in self.palettes:
            raise ValueError(
                f'default_palette={self.default_palette!r} отсутствует в palettes: доступны {sorted(self.palettes)}'
            )
        for name in self.palettes:
            if not _PALETTE_NAME.fullmatch(name):
                raise ValueError(f'имя палитры {name!r}: ожидается [a-z][a-z0-9_-]*')

    def _check_layer_order(self) -> None:
        """Проверить, что слои строго возрастают: порядок и есть инвариант.

        Raises:
            ValueError: Слой повторяет или опережает предыдущий.
        """
        layers = self.layers
        order = (layers.header, layers.sidebar, layers.drawer, layers.popover, layers.critical)
        if list(order) != sorted(set(order)):
            raise ValueError(
                'порядок слоёв обязан строго возрастать по имени: '
                f'header < sidebar < drawer < popover < critical, получено {order}'
            )
