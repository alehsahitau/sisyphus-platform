"""Семантические токены оформления как ссылки на CSS-переменные `--sis-*`.

Компоненты не знают, какой цвет стоит за токеном: они ссылаются на
`var(--sis-*)`, а значения объявляет `design.theme` на узле Theme. За токеном
может быть шкала Radix (следует за темой) или точный бренд-цвет из конфига,
поэтому смена палитры в `config/ui.toml` не требует правок компонентов.
"""

from __future__ import annotations

from dataclasses import dataclass

from src.infrastructure.config.ui import TokenName

__all__ = ['ELEVATION', 'TOKENS', 'VAR_PREFIX', 'css_var']

#: Префикс CSS-переменных Sisyphus.
VAR_PREFIX = '--sis-'


def css_var(name: TokenName) -> str:
    """Вернуть CSS-ссылку на семантический токен.

    Args:
        name: Имя токена из закрытого словаря.

    Returns:
        Строка вида `var(--sis-text-primary)`.
    """
    return f'var({VAR_PREFIX}{name.value.replace("_", "-")})'


@dataclass(frozen=True, slots=True)
class TokenVars:
    """Стабильные имена токенов для строителей компонентов."""

    text_primary: str = css_var(TokenName.TEXT_PRIMARY)
    text_secondary: str = css_var(TokenName.TEXT_SECONDARY)
    text_muted: str = css_var(TokenName.TEXT_MUTED)
    text_subtle: str = css_var(TokenName.TEXT_SUBTLE)
    text_placeholder: str = css_var(TokenName.TEXT_PLACEHOLDER)

    border_default: str = css_var(TokenName.BORDER_DEFAULT)
    border_strong: str = css_var(TokenName.BORDER_STRONG)
    border_control: str = css_var(TokenName.BORDER_CONTROL)
    focus_ring: str = css_var(TokenName.FOCUS_RING)

    surface_page: str = css_var(TokenName.SURFACE_PAGE)
    surface_card: str = css_var(TokenName.SURFACE_CARD)
    surface_sunken: str = css_var(TokenName.SURFACE_SUNKEN)
    surface_raised: str = css_var(TokenName.SURFACE_RAISED)
    surface_chrome: str = css_var(TokenName.SURFACE_CHROME)
    nav_active_bg: str = css_var(TokenName.NAV_ACTIVE_BG)
    nav_active_text: str = css_var(TokenName.NAV_ACTIVE_TEXT)

    message_user_bg: str = css_var(TokenName.MESSAGE_USER_BG)
    message_assistant_bg: str = css_var(TokenName.MESSAGE_ASSISTANT_BG)
    surface_muted_bg: str = css_var(TokenName.SURFACE_MUTED_BG)
    surface_panel_bg: str = css_var(TokenName.SURFACE_PANEL_BG)
    selection_bg: str = css_var(TokenName.SELECTION_BG)
    selection_text: str = css_var(TokenName.SELECTION_TEXT)
    accent_text: str = css_var(TokenName.ACCENT_TEXT)

    accent_brand: str = css_var(TokenName.ACCENT_BRAND)
    on_brand: str = css_var(TokenName.ON_BRAND)
    accent_solid: str = css_var(TokenName.ACCENT_SOLID)
    accent_solid_hover: str = css_var(TokenName.ACCENT_SOLID_HOVER)
    accent_subtle_bg: str = css_var(TokenName.ACCENT_SUBTLE_BG)
    accent_subtle_border: str = css_var(TokenName.ACCENT_SUBTLE_BORDER)
    on_accent: str = css_var(TokenName.ON_ACCENT)
    on_danger: str = css_var(TokenName.ON_DANGER)
    danger_solid: str = css_var(TokenName.DANGER_SOLID)
    danger_solid_hover: str = css_var(TokenName.DANGER_SOLID_HOVER)

    notice_bg: str = css_var(TokenName.NOTICE_BG)
    notice_soft_bg: str = css_var(TokenName.NOTICE_SOFT_BG)
    warning_text: str = css_var(TokenName.WARNING_TEXT)

    success_bg: str = css_var(TokenName.SUCCESS_BG)
    success_text: str = css_var(TokenName.SUCCESS_TEXT)
    success_solid: str = css_var(TokenName.SUCCESS_SOLID)
    success_solid_hover: str = css_var(TokenName.SUCCESS_SOLID_HOVER)
    on_success: str = css_var(TokenName.ON_SUCCESS)
    danger_bg: str = css_var(TokenName.DANGER_BG)
    danger_text: str = css_var(TokenName.DANGER_TEXT)

    diff_added_bg: str = css_var(TokenName.DIFF_ADDED_BG)
    diff_removed_bg: str = css_var(TokenName.DIFF_REMOVED_BG)
    diff_added_text: str = css_var(TokenName.DIFF_ADDED_TEXT)
    diff_removed_text: str = css_var(TokenName.DIFF_REMOVED_TEXT)

    kpi_up_bg: str = css_var(TokenName.KPI_UP_BG)
    kpi_up_text: str = css_var(TokenName.KPI_UP_TEXT)
    kpi_down_bg: str = css_var(TokenName.KPI_DOWN_BG)
    kpi_down_text: str = css_var(TokenName.KPI_DOWN_TEXT)
    highlight_bg: str = css_var(TokenName.HIGHLIGHT_BG)
    highlight_text: str = css_var(TokenName.HIGHLIGHT_TEXT)


#: Единственный экземпляр: строки неизменяемы, отдельное состояние не нужно.
TOKENS = TokenVars()


@dataclass(frozen=True, slots=True)
class ShadowVars:
    """Ссылки на переменные теней `--sis-shadow-*`.

    Тень — не цвет, поэтому она не входит в `TokenName`/`TokenVars`: словарь
    цветов проверяется на полноту отдельно. Значения объявляет `design.theme`
    из секции `[shadows]` конфига.
    """

    card: str = f'var({VAR_PREFIX}shadow-card)'
    raised: str = f'var({VAR_PREFIX}shadow-raised)'


#: Уровни возвышения: карточка действия и приподнятый слой (композер).
ELEVATION = ShadowVars()
