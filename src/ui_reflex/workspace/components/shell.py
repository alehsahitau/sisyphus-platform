"""Оболочка workspace: фасад секций навигации, хрома и страниц.

Секции живут в `shell_<раздел>.py`; прежние импортируемые имена сохранены.
"""

from __future__ import annotations

from src.ui_reflex.workspace.components.shell_chrome import (
    _SIDEBAR_TRANSITION,
    _brand,
    _header,
    _mobile_menu,
    _section_title,
    _sidebar,
    _sidebar_toggle,
    _theme_toggle,
)
from src.ui_reflex.workspace.components.shell_navigation import (
    SUPPORT_FEATURE,
    _hidden_nav_targets,
    _label_display,
    _mobile_display,
    _nav_group_label,
    _nav_groups,
    _nav_item,
    _sidebar_display,
    _support_nav_item,
)
from src.ui_reflex.workspace.components.shell_pages import (
    _authenticated_shell,
    _boot_page,
    _content,
    _login_page,
    _placeholder_content,
    workspace_page,
)
from src.ui_reflex.workspace.components.shell_profile import (
    _PROFILE_MENU_ROW,
    _profile_menu,
    _profile_menu_header,
    _profile_menu_link,
    _profile_menu_logout,
)

__all__ = [
    'SUPPORT_FEATURE',
    '_PROFILE_MENU_ROW',
    '_SIDEBAR_TRANSITION',
    '_authenticated_shell',
    '_boot_page',
    '_brand',
    '_content',
    '_header',
    '_hidden_nav_targets',
    '_label_display',
    '_login_page',
    '_mobile_display',
    '_mobile_menu',
    '_nav_group_label',
    '_nav_groups',
    '_nav_item',
    '_placeholder_content',
    '_profile_menu',
    '_profile_menu_header',
    '_profile_menu_link',
    '_profile_menu_logout',
    '_section_title',
    '_sidebar',
    '_sidebar_display',
    '_sidebar_toggle',
    '_support_nav_item',
    '_theme_toggle',
    'workspace_page',
]
