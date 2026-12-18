"""Навигация workspace: единый реестр разделов, производные карты и разбор URL.

`SECTION_REGISTRY` — единственный литерал: маршрут, иконка, описание и роль в
меню объявлены один раз. Подпись не дублируется полем, а читается из каталога
`nav.<key>`; поэтому новый раздел без ключа в `config/i18n/{ru,en}.toml` падает
на импорте модуля, а не только при сборке компонента.

Модуль не импортирует состояние Reflex и не зависит от роутера: правила
навигации проверяются без поднятия `WorkspaceState`.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from src.ui_reflex.design.layout import BRAND
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve

__all__ = [
    'SECTIONS',
    'SECTION_DESCRIPTIONS',
    'SECTION_GROUPS',
    'SECTION_REGISTRY',
    'SECTION_ROUTES',
    'SECTION_TITLES',
    'SHORTCUT_SECTIONS',
    'SPA_ANCHORS',
    'Menu',
    'Section',
    'SectionGroup',
    'is_known_route',
    'section_from_path',
    'section_spec',
    'sections_in',
    'sections_of_group',
]


class Menu(StrEnum):
    """Где у раздела есть видимый вход.

    `PRIMARY` — рабочая группа рейла, `SECONDARY` — отдельный вход (история),
    `UTILITY` — служебные ссылки внизу рейла (справка, настройки).
    `HIDDEN` — видимого пункта нет: раздел открывается только ссылкой на
    конкретную сущность.
    """

    PRIMARY = 'primary'
    SECONDARY = 'secondary'
    UTILITY = 'utility'
    HIDDEN = 'hidden'


class SectionGroup(StrEnum):
    """Визуальная группа рейла: подпись над пунктами в порядке объявления.

    Группа отвечает только за порядок и заголовок блока; видимость раздела
    задаёт `Menu`, поэтому скрытый раздел не появляется в группе.
    """

    MAIN = 'main'
    CONTEXT = 'context'
    FUTURE = 'future'


@dataclass(frozen=True, slots=True)
class Section:
    """Раздел workspace: адрес, подпись, иконка и место в навигации.

    Attributes:
        key: Стабильный идентификатор: он же ключ каталога `nav.<key>`,
            `data-nav` и `data-nav-target`; менять нельзя без правки JS и e2e.
        route: Канонический адрес раздела; адрес есть у каждого, иначе раздел
            нельзя открыть ссылкой и reload'ом.
        icon: Имя Lucide в snake_case для `rx.icon`.
        description: Одна строка для meta description страницы (RU, SEO).
        menu: Группа меню: основная, служебная или без входа в рейле.
        group: Визуальная группа рейла: подпись блока и порядок пунктов.
        shortcut: Цифра `Alt+<shortcut>`; `None` — клавиши нет. Цифры закреплены
            за разделами и не следуют порядку меню.
        deep_link: Раздел адресует сущность по `/<route>/<id>`; такие пути
            участвуют в разборе URL и не уходят в catch-all.
    """

    key: str
    route: str
    icon: str
    description: str
    menu: Menu = Menu.PRIMARY
    group: SectionGroup = SectionGroup.MAIN
    shortcut: str | None = None
    deep_link: bool = False

    @property
    def label_key(self) -> str:
        """Ключ каталога с подписью раздела."""
        return f'nav.{self.key}'

    @property
    def label(self) -> str:
        """Подпись для `<title>`: язык документа статический, не локаль аккаунта."""
        return resolve(self.label_key, DEFAULT_LOCALE)

    @property
    def title(self) -> str:
        """Заголовок вкладки: раздел первым, бренд-суффикс последним."""
        return f'{self.label} — {BRAND.name}'


#: Порядок реестра — порядок групп меню: сначала основная, затем «История»,
#: затем служебные ссылки и разделы без входа в рейле.
SECTION_REGISTRY: tuple[Section, ...] = (
    Section(
        key='today',
        route='/today',
        icon='sun',
        description='Сводка дня: запуски, решения и ближайшие шаги.',
        shortcut='1',
    ),
    Section(
        key='chat',
        route='/chat',
        icon='message_square',
        description='Чат с ассистентом и рабочие материалы.',
        shortcut='4',
        deep_link=True,
    ),
    Section(
        key='memory',
        route='/memory',
        icon='brain',
        description='Память: предпочтения и процедуры, подтверждённые пользователем.',
        group=SectionGroup.CONTEXT,
        shortcut='6',
    ),
    Section(
        key='mcp',
        route='/mcp',
        icon='plug',
        description='Подключения: пользовательские MCP-серверы и их инструменты.',
        group=SectionGroup.CONTEXT,
        shortcut='7',
    ),
    # Проверка изменений открывается ссылкой на конкретное предложение, а не
    # пунктом рейла: это решение по существующей очереди, а не раздел работы.
    Section(
        key='review',
        route='/review',
        icon='shield_check',
        description='Проверка предложенных изменений: что меняется, зачем и что будет записано.',
        menu=Menu.HIDDEN,
        deep_link=True,
    ),
    # Цели — рабочий раздел: карточка делегирования, статус и решение.
    Section(
        key='goals',
        route='/goals',
        icon='target',
        description='Цели: делегированный результат, проверка и решение по нему.',
        group=SectionGroup.FUTURE,
    ),
    Section(
        key='research',
        route='/research',
        icon='search',
        description='Исследования: фоновые задачи ассистента, статус и готовый результат.',
        group=SectionGroup.FUTURE,
    ),
    Section(
        key='history',
        route='/history',
        icon='history',
        description='История разговоров и журнал запусков.',
        menu=Menu.SECONDARY,
        shortcut='3',
    ),
    Section(
        key='docs',
        route='/docs',
        icon='book_open',
        description='Справка по продукту и разделам.',
        menu=Menu.UTILITY,
    ),
    Section(
        key='settings',
        route='/profile/settings',
        icon='settings',
        description='Настройки: модели, подключения и опасные действия.',
        menu=Menu.UTILITY,
        shortcut='8',
    ),
)

#: Группы рейла в порядке отображения с ключами подписей каталога.
SECTION_GROUPS: tuple[tuple[SectionGroup, str], ...] = (
    (SectionGroup.MAIN, 'nav.group_main'),
    (SectionGroup.CONTEXT, 'nav.group_context'),
    (SectionGroup.FUTURE, 'nav.group_future'),
)

#: Разделы в порядке реестра: валидация раздела и ветки заголовка.
SECTIONS: tuple[str, ...] = tuple(section.key for section in SECTION_REGISTRY)

_BY_KEY: dict[str, Section] = {section.key: section for section in SECTION_REGISTRY}

#: Канонические URL разделов.
SECTION_ROUTES: dict[str, str] = {section.key: section.route for section in SECTION_REGISTRY}

#: Заголовки вкладки: подпись раздела и бренд. В усечённой вкладке читается
#: начало, поэтому название раздела важнее бренда.
SECTION_TITLES: dict[str, str] = {section.key: section.title for section in SECTION_REGISTRY}

#: Описание страницы в одну строку для meta description и OG.
SECTION_DESCRIPTIONS: dict[str, str] = {section.key: section.description for section in SECTION_REGISTRY}

#: Раскладка `Alt+1…8`. `assets/shortcuts.js` повторяет карту, расхождение
#: ловит контракт-тест.
SHORTCUT_SECTIONS: tuple[tuple[str, str], ...] = tuple(
    sorted(
        ((section.shortcut, section.key) for section in SECTION_REGISTRY if section.shortcut is not None),
        key=lambda pair: int(pair[0]),
    )
)

#: Разделы без видимой ссылки, которым нужен скрытый SPA-якорь: горячая
#: клавиша кликает `<a>`, поэтому переход остаётся клиентским. Служебные
#: ссылки (`docs`, `settings`) видимы, поэтому якорь им больше не нужен.
SPA_ANCHORS: tuple[str, ...] = tuple(
    section.key for section in SECTION_REGISTRY if section.menu is Menu.HIDDEN and section.shortcut is not None
)

#: Длинные маршруты первыми: единственный вложенный адрес реестра
#: (`/profile/settings`) не должен матчиться префиксом другого раздела.
_ROUTES_BY_LENGTH: tuple[Section, ...] = tuple(
    sorted(SECTION_REGISTRY, key=lambda section: len(section.route), reverse=True)
)

#: Путь вида `/<раздел>/<id>`: ровно два сегмента.
_DEEP_LINK_SEGMENTS = 2


def section_spec(key: str) -> Section:
    """Вернуть описание раздела по ключу.

    Raises:
        KeyError: Такого раздела нет в реестре.
    """
    return _BY_KEY[key]


def sections_in(menu: Menu) -> tuple[str, ...]:
    """Ключи разделов указанной группы меню в порядке реестра."""
    return tuple(section.key for section in SECTION_REGISTRY if section.menu is menu)


def sections_of_group(group: SectionGroup) -> tuple[str, ...]:
    """Ключи разделов одной визуальной группы среди пунктов основной навигации.

    Скрытые и служебные разделы сюда не попадают: группа описывает блок
    рабочего рейла, а не любое место, где раздел может быть открыт.
    """
    return tuple(section.key for section in SECTION_REGISTRY if section.menu is Menu.PRIMARY and section.group is group)


def _segment_count(path: str) -> int:
    """Число непустых сегментов пути."""
    return len([part for part in path.split('/') if part])


def is_known_route(path: str) -> bool:
    """Путь принадлежит зарегистрированному экрану, а не catch-all."""
    if path == '/':
        return True
    for section in SECTION_REGISTRY:
        if path == section.route:
            return True
        if section.deep_link and path.startswith(f'{section.route}/'):
            return _segment_count(path) == _DEEP_LINK_SEGMENTS
    return False


def section_from_path(path: str) -> str:
    """Раздел workspace по URL; неизвестный путь — «Сегодня»."""
    for section in _ROUTES_BY_LENGTH:
        if path == section.route or path.startswith(f'{section.route}/'):
            return section.key
    return 'today'
