"""Единый реестр горячих клавиш: разделы и действия над чатом.

Клавиши разделов заданы реестром навигации (`SECTION_REGISTRY.shortcut`), а
действия (новый чат, фокус в поле, переход к подтверждениям, снятие фокуса)
живут здесь. «Настройки» строят таблицу из `shortcut_rows`, а `assets/shortcuts.js`
сверяется с тем же списком контракт-тестом: подпись и действие не расходятся
между интерфейсом и клиентским обработчиком.
"""

from __future__ import annotations

from dataclasses import dataclass

from src.ui_reflex.workspace.navigation import SHORTCUT_SECTIONS

__all__ = ['SHORTCUT_ACTIONS', 'ShortcutAction', 'shortcut_rows']


@dataclass(frozen=True, slots=True)
class ShortcutAction:
    """Действие горячей клавиши.

    Attributes:
        key: Отображаемая подпись клавиши (`Alt+N`, `Esc`).
        code: Физическая клавиша (`event.code`) для `shortcuts.js`.
        label_key: Ключ каталога с подписью действия.
        action: Идентификатор действия в клиентском обработчике.
    """

    key: str
    code: str
    label_key: str
    action: str


#: Действия над чатом в порядке показа в «Настройках».
SHORTCUT_ACTIONS: tuple[ShortcutAction, ...] = (
    ShortcutAction('Alt+N', 'KeyN', 'settings.shortcut_new_chat', 'new-chat'),
    ShortcutAction('Alt+M', 'KeyM', 'settings.shortcut_prompt', 'focus-prompt'),
    ShortcutAction('Alt+D', 'KeyD', 'settings.shortcut_decisions', 'focus-approvals'),
    ShortcutAction('Esc', 'Escape', 'settings.shortcut_blur', 'blur'),
)


def shortcut_rows() -> tuple[tuple[str, str], ...]:
    """Все строки таблицы горячих клавиш: разделы `Alt+1…8`, затем действия.

    Returns:
        Пары «подпись клавиши — ключ каталога подписи действия» в порядке
        показа.
    """
    rows: list[tuple[str, str]] = [(f'Alt+{digit}', f'nav.{section}') for digit, section in SHORTCUT_SECTIONS]
    rows.extend((item.key, item.label_key) for item in SHORTCUT_ACTIONS)
    return tuple(rows)
