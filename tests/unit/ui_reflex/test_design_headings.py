"""Контракт заголовочного ряда: одна шкала на весь продукт.

Проверки идут по отрендеренным props и по AST: важно не только то, что `h1`
получает 36 px, но и что секционные заголовки не рендерятся вторыми `h1`.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.ui_reflex.design.headings import eyebrow, page_lead, page_title, section_title
from src.ui_reflex.design.layout import LAYOUT, TYPE
from src.ui_reflex.design.tokens import TOKENS

if TYPE_CHECKING:
    import reflex as rx

_UI_ROOT = Path(__file__).resolve().parents[3] / 'src' / 'ui_reflex'
_WORKSPACE_COMPONENTS = _UI_ROOT / 'workspace' / 'components'


def _props(component: rx.Component) -> str:
    """Все props дерева рендера одним текстом."""
    rendered: dict[str, Any] = component.render()

    def walk(node: Any) -> list[str]:
        if not isinstance(node, dict):
            return []
        found = [str(prop) for prop in node.get('props', [])]
        children = node.get('children')
        for child in children if isinstance(children, list) else []:
            found.extend(walk(child))
        return found

    return ' '.join(walk(rendered))


def test_eyebrow_is_uppercase_and_micro() -> None:
    """Надзаголовок отличается от подписи капсом и трекингом, а не кеглем на глаз."""
    props = _props(eyebrow('Документы'))

    assert f'["fontSize"] : "{TYPE.micro}"' in props
    assert '["textTransform"] : "uppercase"' in props
    assert '["letterSpacing"] : "0.1em"' in props
    assert TOKENS.text_muted in props


def test_page_title_is_h1_with_display_scale() -> None:
    """`h1` — ровно один на экран, 36 px, доступное имя отдельно от слогана."""
    props = _props(page_title('Один опыт. Разные способы представить.', aria_label='Резюме'))

    assert '"as":"h1"' in props or 'as:"h1"' in props
    assert f'["fontSize"] : "{TYPE.display}"' in props
    assert 'aria-label' in props


def test_page_title_accepts_hero_scale() -> None:
    """Стартовый экран использует тот же помощник с кеглем hero."""
    assert f'["fontSize"] : "{TYPE.hero}"' in _props(page_title('Старт', size=TYPE.hero))


def test_page_lead_is_readable_width() -> None:
    """Пояснение не растягивается на всю страницу."""
    props = _props(page_lead('Текст'))

    assert f'["fontSize"] : "{TYPE.body}"' in props
    assert f'["maxWidth"] : "{LAYOUT.reading_width}"' in props


def test_section_title_is_h2() -> None:
    """Заголовок секции — второй уровень: Radix без `as_` дал бы второй `h1`."""
    props = _props(section_title('Модели'))

    assert '"as":"h2"' in props or 'as:"h2"' in props
    assert f'["fontSize"] : "{TYPE.lead}"' in props


def _heading_calls(path: Path) -> list[ast.Call]:
    """Вызовы `rx.heading` в файле — по ним видно, объявлен ли уровень."""
    tree = ast.parse(path.read_text(encoding='utf-8'))
    found: list[ast.Call] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        if not isinstance(function, ast.Attribute) or function.attr != 'heading':
            continue
        if isinstance(function.value, ast.Name) and function.value.id == 'rx':
            found.append(node)
    return found


def _headings_without_level(path: Path) -> int:
    """Сколько `rx.heading` в файле осталось без явного `as_`."""
    return sum(1 for call in _heading_calls(path) if not any(keyword.arg == 'as_' for keyword in call.keywords))


def test_workspace_headings_declare_level() -> None:
    """Ни один заголовок экрана не оставляет уровень на усмотрение Radix.

    `Heading` без `as_` рендерится как `h1`, поэтому экран с шапкой и секциями
    начинался бы с нескольких первых уровней и терял структуру для скринридера.
    """
    # Arrange / Act
    findings = {
        path.name: missing
        for path in sorted(_WORKSPACE_COMPONENTS.glob('*.py'))
        if (missing := _headings_without_level(path))
    }

    # Assert
    assert findings == {}


def test_chat_headings_declare_level() -> None:
    """Чат объявляет уровни: приветствие и заголовок разговора — первые, секции — вторые."""
    # Arrange / Act
    violations = [path.name for path in sorted((_UI_ROOT / 'chat').glob('*.py')) if _headings_without_level(path)]

    # Assert
    assert violations == []


def test_auth_headings_declare_level() -> None:
    """Страница входа объявляет уровень своего единственного заголовка."""
    # Arrange / Act
    violations = [path.name for path in sorted((_UI_ROOT / 'auth').glob('*.py')) if _headings_without_level(path)]

    # Assert
    assert violations == []
