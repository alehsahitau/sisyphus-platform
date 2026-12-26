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
from typing import Any, overload
from urllib.parse import quote

from src.ui_reflex.design.layout import BRAND
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve

__all__ = [
    'CATCH_ALL_ROUTE',
    'DEEPLINK_ROUTE_PATTERNS',
    'ROOT_ROUTE',
    'SECTIONS',
    'SECTION_DESCRIPTIONS',
    'SECTION_GROUPS',
    'SECTION_REGISTRY',
    'SECTION_ROUTES',
    'SECTION_TITLES',
    'SHARE_ROUTE',
    'SHARE_ROUTE_PATTERN',
    'SHORTCUT_SECTIONS',
    'SPA_ANCHORS',
    'Menu',
    'Section',
    'SectionGroup',
    'conversation_route',
    'is_known_route',
    'memory_route',
    'review_route',
    'router_param',
    'router_path',
    'router_route_id',
    'section_from_path',
    'section_route',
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
        description='Память: файлы, история ревизий, предложения и пользовательские скиллы.',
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

#: Маршруты, не принадлежащие реестру разделов: корень, catch-all и ссылка.
ROOT_ROUTE = '/'
CATCH_ALL_ROUTE = '/[[...splat]]'
SHARE_ROUTE = '/share'
SHARE_ROUTE_PATTERN = f'{SHARE_ROUTE}/[token]'

#: Шаблоны динамических страниц: `RouterData.route_id` в Reflex 0.12.1 отдаёт
#: именно шаблон, поэтому приложение регистрирует их из одного владельца.
_DEEPLINK_ARGS: dict[str, str] = {
    'chat': 'conversation_id',
    'review': 'proposal_id',
}
DEEPLINK_ROUTE_PATTERNS: dict[str, str] = {key: f'{SECTION_ROUTES[key]}/[{arg}]' for key, arg in _DEEPLINK_ARGS.items()}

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


def section_route(section: str) -> str:
    """Канонический URL раздела из реестра.

    Raises:
        KeyError: Раздел не зарегистрирован.
    """
    return SECTION_ROUTES[section]


@overload
def _with_id(base: str, identifier: str) -> str: ...


@overload
def _with_id(base: str, identifier: Any) -> Any: ...


def _with_id(base: str, identifier: Any) -> Any:
    """Адрес сущности раздела: строка для Python, конкатенация для `Var`."""
    if isinstance(identifier, str):
        return f'{base}/{identifier}' if identifier else base
    # `Var` из item-выражения бывает `ArrayCastedVar`: без `.to(str)` `+`
    # отклоняет объединённый тип, а f-string подставляет Python-объект, не JS.
    cast = getattr(identifier, 'to', None)
    if callable(cast):
        return base + '/' + cast(str)
    return f'{base}/{identifier}'


@overload
def conversation_route(conversation_id: str = '') -> str: ...


@overload
def conversation_route(conversation_id: Any) -> Any: ...


def conversation_route(conversation_id: Any = '') -> Any:
    """Адрес разговора: без id — список чатов, с id — конкретный разговор."""
    return _with_id(section_route('chat'), conversation_id)


@overload
def review_route(proposal_id: str = '') -> str: ...


@overload
def review_route(proposal_id: Any) -> Any: ...


def review_route(proposal_id: Any = '') -> Any:
    """Адрес проверки предложения: без id — очередь решений."""
    return _with_id(section_route('review'), proposal_id)


def memory_route(*, tab: str = '', revision: str = '', proposal: str = '') -> str:
    """Адрес раздела памяти с выбранной вкладкой, ревизией истории или предложением скилла.

    Query-параметры собираются здесь: компоненты и уведомления не держат
    литеральный адрес `/memory?...` и переживают изменение маршрута раздела.
    """
    base = section_route('memory')
    params: list[str] = []
    if tab:
        params.append(f'tab={quote(str(tab), safe="")}')
    if revision:
        params.append(f'revision={quote(str(revision), safe="")}')
    if proposal:
        params.append(f'proposal={quote(str(proposal), safe="")}')
    if not params:
        return base
    return f'{base}?{"&".join(params)}'


def _router_page(router: Any) -> Any:
    """Страница роутера без deprecated-свойства `RouterData.page` по умолчанию.

    Настоящий `RouterData` хранит страницу в поле `_page`; свойство `page`
    оставлено только фолбэком для фейковых роутеров старых юнит-тестов.
    """
    page = getattr(router, '_page', None)
    if page is not None:
        return page
    return getattr(router, 'page', None)


def router_route_id(router: Any) -> str:
    """Шаблон сработавшего маршрута из `RouterData.route_id` (Reflex 0.12.1)."""
    route = str(getattr(router, 'route_id', '') or '')
    if route:
        return route
    page = _router_page(router)
    return str(getattr(page, 'path', '') or '')


def router_path(router: Any) -> str:
    """Браузерный путь из `RouterData.url.path`, с фолбэком на шаблон маршрута.

    `route_id` и `page.path` в Reflex 0.12.1 — matched route pattern
    (`/chat/[conversation_id]`), а не адрес браузера; сравнивать с конкретным
    `/chat/<id>` можно только `url.path`.
    """
    url = getattr(router, 'url', None)
    path = str(getattr(url, 'path', '') or '')
    if path:
        # React Router отдаёт asPath с завершающим `/`; корень остаётся `/`.
        return path.rstrip('/') or '/'
    return router_route_id(router)


def router_param(router: Any, name: str) -> str:
    """Значение параметра маршрута или query из router data.

    В 0.12.1 `RouterData.page` помечен deprecated, но динамические параметры
    приходят в `query` и попадают в `params` поля `_page`; чтение поля напрямую
    не поднимает deprecation-warning. `url.query_parameters` — резерв для
    фейковых роутеров без `_page`.
    """
    page = _router_page(router)
    params = getattr(page, 'params', None) or {}
    if name in params:
        return str(params.get(name) or '')
    url = getattr(router, 'url', None)
    query = getattr(url, 'query_parameters', None) or {}
    return str(query.get(name) or '')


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
