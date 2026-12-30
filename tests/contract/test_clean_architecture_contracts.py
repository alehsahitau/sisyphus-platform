"""Контрактные тесты соблюдения `typing.Protocol` и инвариантов слоёв Clean Architecture."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from src.application.identity.ports import (
    AgentRegistryPort,
    AuthPort,
    DeclarativeMemoryStorePort,
    IdentityUserRepositoryPort,
    SessionAuthPort,
)
from src.application.mcp.ports import UserMCPMutationPort
from src.application.shared.ports import (
    AgentRuntimeCachePort,
    RunExecutorPort,
    RunSteeringPort,
)
from src.application.speech.service import SpeechTranscriptionService
from src.domain.ports import UserRepositoryPort
from src.infrastructure.agent_runtime import RegistryRunExecutor
from tests.contract.test_protocol_contracts import _declared_ports as _ast_declared_ports
from tests.support.container import build_test_container
from tests.support.coverage_ast import missing_integration_adapters, read_sources

if TYPE_CHECKING:
    from src.bootstrap import AppContainer

#: Внешние зависимости слоёв domain/application: только stdlib и свои пакеты.
#: Allowlist, а не blacklist: новый фреймворк в ядре падает сразу.
_LAYER_IMPORT_ALLOWLIST: dict[str, tuple[str, ...]] = {
    'domain': ('src.domain',),
    'application': ('src.application', 'src.domain'),
}


def _disallowed_layer_imports(source: str, layer: str) -> list[str]:
    """Импорты вне stdlib и разрешённых пакетов слоя, включая `TYPE_CHECKING`."""
    allowed = _LAYER_IMPORT_ALLOWLIST[layer]
    stdlib = sys.stdlib_module_names
    return [
        module
        for module in _imported_modules(source)
        if not _module_allowed(module, allowed) and module.split('.')[0] not in stdlib
    ]


#: Операции контейнера, которые UI вызывает как прикладной фасад.
_UI_CONTAINER_LIFECYCLE: frozenset[str] = frozenset({'ensure_runtime_ready'})

#: Поля, имя которых начинается с операции прикладного слоя, а не адаптера.
_UI_CONTAINER_OPERATION_SUFFIXES: tuple[str, ...] = (
    '_use_case',
    '_use_cases',
    '_query',
    '_queries',
    '_service',
    '_services',
)

#: Модуль-владелец аннотаций `AppContainer` для проверки типа поля UI-операции.
_APP_CONTAINER_PATH = Path('src/bootstrap/container.py')

#: Слои, чьи типы допустимы в поле `AppContainer`, доступном UI. UI видит только
#: прикладной фасад (`src.application.*`), а не порты домена и не адаптеры.
_UI_CONTAINER_TYPE_PACKAGE = 'src.application'

#: Матрица внутренних зависимостей `src.<layer>`; composition root связывает все.
#: Узкие контракты: `agent_core` — `config`/`logging`/`masking`/`http`/владелец пула `persistence.postgres_pool`, `ui_reflex` — `config`/`logging`/`runtime`.
_LAYER_MATRIX: dict[str, tuple[str, ...]] = {
    'domain': ('src.domain',),
    'application': ('src.application', 'src.domain'),
    'agent_core': (
        'src.agent_core',
        'src.infrastructure.config',
        'src.infrastructure.http',
        'src.infrastructure.logging',
        'src.infrastructure.masking',
        'src.infrastructure.persistence.postgres_pool',
    ),
    'infrastructure': ('src.infrastructure', 'src.domain', 'src.application', 'src.agent_core'),
    'bootstrap': ('src.bootstrap', 'src.domain', 'src.application', 'src.agent_core', 'src.infrastructure'),
    'ui_reflex': (
        'src.ui_reflex',
        'src.application',
        'src.bootstrap',
        'src.infrastructure.config',
        'src.infrastructure.logging',
        # Чистый протокол HMAC-канала/сигнала LISTEN/NOTIFY без БД и пула.
        'src.infrastructure.persistence.pg_notify',
        'src.infrastructure.runtime',
    ),
}


#: Функции, импортирующие модуль по строковому имени в рантайме.
_DYNAMIC_IMPORT_CALLABLES: frozenset[str] = frozenset({'import_module', '__import__'})


def _dynamic_import_names(tree: ast.AST) -> set[str]:
    """Локальные имена, под которыми доступен динамический импорт.

    Имена `import_module`/`__import__` считаются импортом безусловно: ложное
    срабатывание безопаснее пропуска запрещённой зависимости. `as`-алиасы
    (`from importlib import import_module as load`) добавляются по ImportFrom;
    атрибутная форма (`il.import_module`) сравнивается по хвосту в `_imported_modules`.
    """
    names = set(_DYNAMIC_IMPORT_CALLABLES)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names if alias.name in _DYNAMIC_IMPORT_CALLABLES)
    return names


def _dynamic_import_module(node: ast.Call, names: set[str]) -> str | None:
    """Вернуть имя модуля из `import_module('...')`/`__import__('...')`, если оно константно.

    Не-константный аргумент (`import_module(config.module)`) не угадывается:
    это граница статического анализа, а не разрешение на импорт.
    """
    func = node.func
    if isinstance(func, ast.Name):
        matched = func.id in names
    elif isinstance(func, ast.Attribute):
        matched = func.attr in _DYNAMIC_IMPORT_CALLABLES
    else:
        return None
    if not matched:
        return None
    target = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == 'name'), None)
    if isinstance(target, ast.Constant) and isinstance(target.value, str):
        return target.value
    return None


def _imported_modules(source: str) -> list[str]:
    """Вернуть модули из `import x`, `from x import y` и динамического импорта.

    Динамическая форма (`importlib.import_module('src.x')`, `__import__(...)`)
    с константным именем учитывается наравне со статической: иначе запрещённая
    зависимость обходится одним вызовом и матрица слоёв перестаёт быть гейтом.
    """
    tree = ast.parse(source)
    dynamic_names = _dynamic_import_names(tree)
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.append(node.module)
        elif isinstance(node, ast.Call):
            module = _dynamic_import_module(node, dynamic_names)
            if module is not None:
                modules.append(module)
    return modules


def _module_allowed(module: str, allowed: tuple[str, ...]) -> bool:
    """Считать модуль разрешённым, если он совпадает с префиксом или вложен в него."""
    return any(module == prefix or module.startswith(f'{prefix}.') for prefix in allowed)


_CONTAINER_GETTER = 'get_app_container'
_CONTAINER_FACTORY = 'create_app_container'
_CONTAINER_TYPE = 'AppContainer'

#: Integration-модули parity-контура: им разрешён тестовый двойник для сравнения.
_PARITY_PORT_TESTS: frozenset[str] = frozenset(
    {
        'tests/integration/test_port_parity.py',
        'tests/integration/test_postgres_ports_parity.py',
    }
)

#: Модули composition root, из которых импорт порождает контейнер.
_CONTAINER_SOURCE_MODULES: frozenset[str] = frozenset({'src.bootstrap', 'src.bootstrap.container'})

#: Вызовы этих имён (в прямом, алиасированном или атрибутном виде) дают контейнер.
_CONTAINER_CALLABLES: frozenset[str] = frozenset({_CONTAINER_GETTER, _CONTAINER_FACTORY})

#: Поле, имя которого нельзя определить статически: `getattr(container, name)`.
_CONTAINER_DYNAMIC_ATTRIBUTE = '<dynamic>'

#: Параметр с этим именем считает контейнером даже при `Any`-аннотации: UI
#: прячет импорт `src.bootstrap` за `TYPE_CHECKING` и стирает тип на границе.
_CONTAINER_PARAMETER_NAME = 'container'


def _imported_container_callables(tree: ast.AST) -> set[str]:
    """Имена getter'а и factory, импортированные из composition root."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in _CONTAINER_SOURCE_MODULES:
            names.update(alias.asname or alias.name for alias in node.names if alias.name in _CONTAINER_CALLABLES)
    return names


def _container_getter_names(tree: ast.AST) -> set[str]:
    """Имена, вызов которых порождает контейнер.

    Учитываются импорт из `src.bootstrap` и `src.bootstrap.container`, его
    переименование и присваивание getter'а или factory другому имени:
    `X = get_app_container` сохраняет источник контейнера для `X()`.
    """
    names = set(_CONTAINER_CALLABLES) | _imported_container_callables(tree)
    bindings: list[tuple[ast.AST, ast.AST]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            bindings.extend((target, node.value) for target in node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            bindings.append((node.target, node.value))
    changed = True
    while changed:
        changed = False
        for target, value in bindings:
            if isinstance(value, ast.Name):
                source_name = value.id
            elif isinstance(value, ast.Attribute):
                source_name = value.attr
            else:
                source_name = None
            if source_name is not None and source_name in names:
                discovered = _target_names(target)
                if any(name not in names for name in discovered):
                    names.update(discovered)
                    changed = True
    return names


def _is_container_call(node: ast.AST | None, getters: set[str]) -> bool:
    """Вернуть `True` для прямого или алиасированного вызова getter'а или factory."""
    if not isinstance(node, ast.Call):
        return False
    if isinstance(node.func, ast.Name):
        return node.func.id in getters
    if isinstance(node.func, ast.Attribute):
        return node.func.attr in _CONTAINER_CALLABLES
    return False


def _target_names(target: ast.AST) -> list[str]:
    """Вернуть имена целей присваивания, включая `self.attr` и распаковку."""
    if isinstance(target, (ast.Name, ast.Attribute)):
        return [ast.unparse(target)]
    if isinstance(target, (ast.Tuple, ast.List)):
        names: list[str] = []
        for element in target.elts:
            names.extend(_target_names(element))
        return names
    return []


def _annotation_is_container(annotation: ast.expr | None) -> bool:
    """Аннотация называет `AppContainer` (в том числе строкой или через `|`)."""
    if annotation is None:
        return False
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        return re.search(rf'\b{_CONTAINER_TYPE}\b', annotation.value) is not None
    if isinstance(annotation, ast.Name):
        return annotation.id == _CONTAINER_TYPE
    if isinstance(annotation, ast.Attribute):
        return annotation.attr == _CONTAINER_TYPE
    if isinstance(annotation, ast.BinOp):
        return _annotation_is_container(annotation.left) or _annotation_is_container(annotation.right)
    return False


def _container_parameter_names(tree: ast.AST) -> set[str]:
    """Имена параметров, которым передан контейнер: аннотация или конвенция UI."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            continue
        arguments = (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs)
        for argument in arguments:
            if argument.arg == _CONTAINER_PARAMETER_NAME or _annotation_is_container(argument.annotation):
                names.add(argument.arg)
    return names


def _container_factory_names(tree: ast.AST) -> set[str]:
    """Имена локальных функций, возвращающих `AppContainer`."""
    return {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _annotation_is_container(node.returns)
    }


def _is_container_expression(node: ast.AST, getters: set[str], factories: set[str], names: set[str]) -> bool:
    """Выражение порождает контейнер: getter, helper с типом возврата или алиас."""
    if isinstance(node, ast.Await):
        return _is_container_expression(node.value, getters, factories, names)
    if _is_container_call(node, getters):
        return True
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in factories:
        return True
    return isinstance(node, (ast.Name, ast.Attribute)) and ast.unparse(node) in names


def _collect_container_aliases(tree: ast.AST, getters: set[str], factories: set[str]) -> set[str]:
    """Собрать имена и `self.attr`, которым присвоен контейнер.

    Источники — getter, параметры `AppContainer`, helper-функции с таким типом
    возврата и цепочки присваиваний: `container` из параметра не должен
    выпадать из контракта только потому, что пришёл не из `get_app_container()`.
    """
    names = _container_parameter_names(tree)
    bindings: list[tuple[ast.AST, ast.AST]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            bindings.extend((target, node.value) for target in node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            bindings.append((node.target, node.value))
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            bindings.append((node.optional_vars, node.context_expr))
    changed = True
    while changed:
        changed = False
        for target, value in bindings:
            if _is_container_expression(value, getters, factories, names):
                discovered = _target_names(target)
                if any(name not in names for name in discovered):
                    names.update(discovered)
                    changed = True
    return names


def _getattr_container_attribute(
    node: ast.Call,
    getters: set[str],
    factories: set[str],
    aliases: set[str],
) -> str | None:
    """Вернуть имя поля из `getattr(container, ...)`, если база — контейнер.

    Не-константный второй аргумент не позволяет статически выбрать поле:
    возвращается sentinel, который заваливает allowlist. Иначе проверка
    становится fail-open и обходится вызовом `getattr(container, name)`.
    """
    if len(node.args) < 2:
        return None
    if not _is_container_expression(node.args[0], getters, factories, aliases):
        return None
    key = node.args[1]
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        return key.value
    return _CONTAINER_DYNAMIC_ATTRIBUTE


def _ui_container_attributes(source: str) -> list[str]:
    """Собрать атрибуты контейнера, к которым обращается UI-модуль.

    Учитываются прямые формы: `get_app_container().attr`,
    `create_app_container().attr`, присваивание (`container`, `self._container`,
    распаковка, walrus, `with ... as`), `getattr(container, 'attr')`, импорт
    getter'а или factory под другим именем, алиас getter'а как объекта,
    параметры `AppContainer` и возвращаемые значения helper-функций.
    """
    tree = ast.parse(source)
    getters = _container_getter_names(tree)
    factories = _container_factory_names(tree)
    aliases = _collect_container_aliases(tree, getters, factories)
    attributes: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            if _is_container_expression(node.value, getters, factories, aliases):
                attributes.append(node.attr)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'getattr':
            attribute = _getattr_container_attribute(node, getters, factories, aliases)
            if attribute is not None:
                attributes.append(attribute)
    return attributes


def _app_container_annotations(container_source: str) -> dict[str, str]:
    """Собрать аннотации полей класса `AppContainer` из исходника."""
    tree = ast.parse(container_source)
    annotations: dict[str, str] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or node.name != _CONTAINER_TYPE:
            continue
        for statement in node.body:
            if (
                isinstance(statement, ast.AnnAssign)
                and isinstance(statement.target, ast.Name)
                and statement.annotation is not None
            ):
                annotations[statement.target.id] = ast.unparse(statement.annotation)
        break
    return annotations


def _app_container_type_imports(container_source: str) -> dict[str, str]:
    """Сопоставить локальное имя типа из модуля контейнера полному пути модуля."""
    tree = ast.parse(container_source)
    imports: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                if alias.name != '*':
                    imports[alias.asname or alias.name] = f'{node.module}.{alias.name}'
        elif isinstance(node, ast.Import):
            for alias in node.names:
                imports[alias.asname or alias.name.split('.')[0]] = alias.name
    return imports


def _attribute_type_name(annotation: ast.Attribute, imports: dict[str, str]) -> str:
    """Вернуть полное имя типа из `module.Type`/`module.sub.Type`."""
    parts: list[str] = []
    current: ast.expr = annotation
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        root = imports.get(current.id, current.id)
        return f'{root}.{".".join(reversed(parts))}'
    return '<unresolved>'


def _parsed_string_type_names(annotation: ast.expr, imports: dict[str, str]) -> list[str] | None:
    """Разобрать строковую аннотацию; `None`, если это не строка."""
    if not isinstance(annotation, ast.Constant) or not isinstance(annotation.value, str):
        return None
    try:
        parsed = ast.parse(annotation.value, mode='eval').body
    except SyntaxError:
        return ['<unresolved>']
    return _annotation_type_names(parsed, imports)


def _annotation_type_names(annotation: ast.expr, imports: dict[str, str]) -> list[str]:
    """Развернуть аннотацию в полностью квалифицированные имена типов.

    Поддерживаются `Name`, `Attribute`, `Union`/`|`, подписки и строковые
    аннотации; нераспознанная форма возвращает маркер, который отклоняется
    проверкой fail-closed.
    """
    parsed = _parsed_string_type_names(annotation, imports)
    if parsed is not None:
        return parsed
    if isinstance(annotation, ast.Constant) and annotation.value is None:
        return []
    if isinstance(annotation, ast.Name):
        result = [imports.get(annotation.id, annotation.id)]
    elif isinstance(annotation, ast.Attribute):
        result = [_attribute_type_name(annotation, imports)]
    elif isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        result = _annotation_type_names(annotation.left, imports) + _annotation_type_names(annotation.right, imports)
    elif isinstance(annotation, ast.Subscript):
        result = _annotation_type_names(annotation.value, imports) + _annotation_type_names(annotation.slice, imports)
    elif isinstance(annotation, (ast.Tuple, ast.List)):
        result = [name for element in annotation.elts for name in _annotation_type_names(element, imports)]
    else:
        result = ['<unresolved>']
    return result


def _ui_container_annotation_allowed(annotation: str, imports: dict[str, str]) -> bool:
    """Разрешить полю UI-контракта только тип из `src.application` без `Any`."""
    try:
        parsed = ast.parse(annotation, mode='eval').body
    except SyntaxError:
        return False
    names = _annotation_type_names(parsed, imports)
    if not names:
        return False
    return all(
        name.startswith(f'{_UI_CONTAINER_TYPE_PACKAGE}.') or name == _UI_CONTAINER_TYPE_PACKAGE for name in names
    )


def _container_surface(container_source: str | None = None) -> tuple[dict[str, str], dict[str, str]]:
    """Вернуть аннотации и импорты `AppContainer` (реального или переданного)."""
    source = container_source if container_source is not None else _APP_CONTAINER_PATH.read_text(encoding='utf-8')
    return _app_container_annotations(source), _app_container_type_imports(source)


def _ui_container_offenders(source: str) -> list[str]:
    """Атрибуты контейнера из UI-модуля, выходящие за прикладной фасад.

    Суффикс имени (`_use_case`/`_query`/`_service`) — только первичный фильтр:
    итоговое решение принимает аннотация поля в `AppContainer`. Поле с `Any`
    или инфраструктурным/доменным типом (даже с суффиксом `_service`), как и
    неизвестное поле, отклоняется: UI не должен получать адаптер через
    контейнер под прикладным именем.
    """
    annotations, imports = _container_surface()
    return _ui_container_offenders_for(source, annotations, imports)


def _ui_container_offenders_for(
    source: str,
    annotations: dict[str, str],
    imports: dict[str, str],
) -> list[str]:
    """Проверить атрибуты UI-модуля против переданной поверхности контейнера."""
    offenders: list[str] = []
    for attribute in _ui_container_attributes(source):
        if attribute in _UI_CONTAINER_LIFECYCLE:
            continue
        if attribute == _CONTAINER_DYNAMIC_ATTRIBUTE:
            offenders.append(attribute)
            continue
        annotation = annotations.get(attribute)
        if annotation is None or not attribute.endswith(_UI_CONTAINER_OPERATION_SUFFIXES):
            offenders.append(attribute)
            continue
        if not _ui_container_annotation_allowed(annotation, imports):
            offenders.append(attribute)
    return offenders


#: Конструкторы, которые entrypoint не вызывает: пул и Postgres-адаптеры
#: принадлежат composition root.
_ENTRYPOINT_FORBIDDEN_CONSTRUCTORS: frozenset[str] = frozenset({'AsyncConnectionPool', 'AsyncConnection'})


def _import_aliases(tree: ast.AST) -> dict[str, str]:
    """Локальное имя импорта → оригинальное имя модуля или символа.

    Покрыты `import module as m` и `from module import name as n`. Присваивания
    alias'ов вне импорта (`Q = P`) не входят в охват: это динамическая связь,
    которую AST-проверка без исполнения кода не проследит.
    """
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name == '*':
                    continue
                aliases[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.Import):
            for alias in node.names:
                aliases[alias.asname or alias.name.split('.')[0]] = alias.name
    return aliases


def _entrypoint_lifecycle_offenses(source: str) -> list[str]:
    """Найти инстанциацию пула или Postgres-адаптера в entrypoint.

    Для `Name(...)` локальное имя резолвится в оригинал импорта один раз, поэтому
    `from psycopg_pool import AsyncConnectionPool as P; P()` — тоже нарушение.
    Для `module.Name(...)` сравнивается хвост атрибута. Присваивания alias'ов
    (`Q = P` вне импорта) не резолвятся — это осознанная граница охвата.
    """
    tree = ast.parse(source)
    aliases = _import_aliases(tree)
    offenses: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            name = aliases.get(node.func.id, node.func.id)
        elif isinstance(node.func, ast.Attribute):
            name = node.func.attr
        else:
            continue
        if name in _ENTRYPOINT_FORBIDDEN_CONSTRUCTORS or name.startswith('Postgres'):
            offenses.append(f'{name} (строка {node.lineno})')
    return offenses


#: Аргументы прикладных вызовов, которыми UI передаёт identity пользователя.
_IDENTITY_KEYWORDS: frozenset[str] = frozenset({'user_id', 'actor_user_id', 'userId'})

#: Корни выражений, пришедших от клиента: payload события, form/route-ввод.
_CLIENT_INPUT_ROOTS: frozenset[str] = frozenset(
    {
        'command',
        'client',
        'client_state',
        'envelope',
        'event',
        'form_data',
        'params',
        'payload',
        'request',
        'router_data',
    }
)


def _is_trusted_principal_call(node: ast.AST) -> bool:
    """Доверен только голый `principal(request)` из `src/ui_reflex/api/auth.py`.

    HTTP-граница получает principal из cookie/Bearer-сессии внутри middleware;
    аргумент `request` здесь — серверный ASGI-объект. Любая другая форма
    (`principal(payload)`, `obj.principal(...)`) доверенной не считается:
    иначе клиентский payload можно было бы замаскировать под проверенный
    источник identity.
    """
    if not isinstance(node, ast.Call):
        return False
    if not isinstance(node.func, ast.Name) or node.func.id != 'principal':
        return False
    if node.keywords or len(node.args) != 1:
        return False
    argument = node.args[0]
    return isinstance(argument, ast.Name) and argument.id == 'request'


def _mentions_client_input(node: ast.AST, tainted: set[str]) -> bool:
    """Выражение ссылается на клиентский ввод прямо или через локальное имя.

    Вызов `principal(...)` считается доверенной границей: его аргумент не
    делает выражение клиентским.
    """
    if _is_trusted_principal_call(node):
        return False
    if isinstance(node, ast.Name) and (node.id in _CLIENT_INPUT_ROOTS or node.id in tainted):
        return True
    if isinstance(node, ast.Attribute) and ast.unparse(node) in tainted:
        return True
    return any(_mentions_client_input(child, tainted) for child in ast.iter_child_nodes(node))


def _client_sourced_names(tree: ast.AST) -> set[str]:
    """Локальные имена, которым транзитивно присвоено клиентское выражение."""
    names: set[str] = set()
    bindings: list[tuple[ast.AST, ast.AST]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            bindings.extend((target, node.value) for target in node.targets)
        elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
            bindings.append((node.target, node.value))
    changed = True
    while changed:
        changed = False
        for target, value in bindings:
            if _mentions_client_input(value, names):
                discovered = _target_names(target)
                if any(name not in names for name in discovered):
                    names.update(discovered)
                    changed = True
    return names


def _client_identity_offenses(source: str) -> list[str]:
    """Найти прикладные вызовы, которым identity передана из клиентского ввода.

    Допустимы `self._principal()`, `PrincipalState` и серверные поля состояния;
    `payload`, `event`, `form_data`, `params` и производные от них — нарушение.
    Проверяются ключевые аргументы (`user_id`, `actor_user_id`, `userId`): так
    identity передают прикладные порты и DTO. Позиционная передача в охват не
    входит — без резолва вызываемого объекта её нельзя отличить от любого
    другого аргумента.
    """
    tree = ast.parse(source)
    tainted = _client_sourced_names(tree)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for keyword in node.keywords:
            if keyword.arg not in _IDENTITY_KEYWORDS:
                continue
            if _mentions_client_input(keyword.value, tainted):
                offenders.append(f'{keyword.arg}={ast.unparse(keyword.value)}')
    return offenders


def _layer_violations(py_file: Path, source: str) -> list[str]:
    """Собрать импорты файла, выходящие за матрицу его слоя."""
    layer = py_file.relative_to('src').parts[0]
    allowed = _LAYER_MATRIX[layer]
    return [
        f'{py_file}: {module}'
        for module in _imported_modules(source)
        if module.startswith('src.') and not _module_allowed(module, allowed)
    ]


def _static_adapter_conformance(container: AppContainer) -> None:
    """Статические probes: адаптеры обязаны присваиваться переменным типа порта.

    Вызывается из `test_concrete_adapters_satisfy_domain_and_application_protocols`:
    рантайм доказывает только структурное наличие и доступность полей. Совпадение
    сигнатур методов — зона `make typecheck`: ty разбирает эти присваивания.
    """
    users: UserRepositoryPort = container.user_repo
    identity_users: IdentityUserRepositoryPort = container.user_repo
    registry: AgentRegistryPort = container.registry
    auth: AuthPort = container.auth_service
    session_auth: SessionAuthPort = container.auth_service
    transcription: SpeechTranscriptionService = container.transcription_service
    memory: DeclarativeMemoryStorePort = container.memory_store
    executor: RunExecutorPort = RegistryRunExecutor(registry=container.registry)
    steering: RunSteeringPort = RegistryRunExecutor(registry=container.registry)
    _ = (
        users,
        identity_users,
        registry,
        auth,
        session_auth,
        transcription,
        memory,
        executor,
        steering,
    )


def test_import_extractor_sees_both_ast_forms() -> None:
    """Extractor обязан находить и `import x`, и `from x import y`."""
    source = 'import src.infrastructure.persistence.runs.run_store_postgres\nfrom src.agent_core.mcp import client\n'

    assert _imported_modules(source) == [
        'src.infrastructure.persistence.runs.run_store_postgres',
        'src.agent_core.mcp',
    ]


def test_import_extractor_sees_dynamic_imports() -> None:
    """`import_module`/`__import__` с константой — тот же импорт, а не «ничего».

    Динамическая форма иначе молча проходит мимо матрицы слоёв: модуль,
    спрятанный за `importlib`, не попадает в AST и проверка становится
    fail-open. Алиас импорта (`as load`) и `import importlib as il` резолвятся;
    вызов с не-константным именем не угадывается.
    """
    source = """
import importlib
import importlib as il
from importlib import import_module as load

importlib.import_module('src.infrastructure.persistence')
il.import_module('src.ui_reflex.state')
load('src.agent_core.mcp')
__import__('src.bootstrap.container')
load(module_name)
"""

    assert sorted(module for module in _imported_modules(source) if module.startswith('src.')) == [
        'src.agent_core.mcp',
        'src.bootstrap.container',
        'src.infrastructure.persistence',
        'src.ui_reflex.state',
    ]


def test_dependency_matrix_rejects_forbidden_edges_in_both_forms() -> None:
    """Матрица отвергает запрещённую зависимость независимо от синтаксиса импорта."""
    assert not _module_allowed('src.infrastructure.persistence.runs.run_store_postgres', _LAYER_MATRIX['domain'])
    assert not _module_allowed('src.agent_core.mcp', _LAYER_MATRIX['application'])
    assert not _module_allowed('src.infrastructure.persistence.runs.run_store_postgres', _LAYER_MATRIX['agent_core'])
    assert not _module_allowed('src.domain.entities', _LAYER_MATRIX['ui_reflex'])
    assert not _module_allowed('reflex', _LAYER_MATRIX['bootstrap'])


def test_dependency_matrix_keeps_declared_edges() -> None:
    """Разрешённые рёбра не ломаются: composition root и узкие поверхности."""
    assert _module_allowed('src.domain.entities', _LAYER_MATRIX['application'])
    assert _module_allowed('src.application.runs.dto', _LAYER_MATRIX['infrastructure'])
    assert _module_allowed('src.infrastructure.logging', _LAYER_MATRIX['agent_core'])
    assert _module_allowed('src.infrastructure.persistence.postgres_pool', _LAYER_MATRIX['agent_core'])
    assert _module_allowed('src.infrastructure.runtime', _LAYER_MATRIX['ui_reflex'])
    assert _module_allowed('src.infrastructure.persistence.runs.run_store_postgres', _LAYER_MATRIX['bootstrap'])


def test_ui_container_extractor_catches_parameter_alias() -> None:
    """Контейнер, пришедший параметром `AppContainer`, не выпадает из контракта.

    Доминирующий путь UI — передать контейнер в helper-функцию параметром;
    экстрактор обязан видеть такой доступ, а не только `get_app_container()`.
    """
    source = """
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.bootstrap import AppContainer


async def load(view: HistoryView, container: AppContainer) -> None:
    rows = await container.list_runs_query.execute(user_id=view.user_id)
    view.user = await container.user_repo.get(view.user_id)
"""

    assert _ui_container_offenders(source) == ['user_repo']


def test_ui_container_extractor_catches_helper_return() -> None:
    """Контейнер из helper-функции с типом возврата `AppContainer` тоже проверяется."""
    source = """
from __future__ import annotations

from typing import TYPE_CHECKING

from src.bootstrap import get_app_container

if TYPE_CHECKING:
    from src.bootstrap import AppContainer


def _resolve_container() -> AppContainer:
    return get_app_container()


async def load(view: HistoryView) -> None:
    view.user = await _resolve_container().user_repo.get(view.user_id)
"""

    assert _ui_container_offenders(source) == ['user_repo']


def test_ui_container_extractor_keeps_application_facade() -> None:
    """Прикладные операции контейнера через параметр остаются разрешёнными."""
    source = """
from __future__ import annotations

async def load(view: HistoryView, container: AppContainer) -> None:
    await container.ensure_runtime_ready()
    rows = await container.list_runs_query.execute(user_id=view.user_id)
    await container.get_goal_query.execute(user_id=view.user_id)
"""

    assert _ui_container_offenders(source) == []


def test_ui_container_contract_rejects_infra_adapter_even_with_service_suffix() -> None:
    """Суффикс `_service` не пропускает адаптер: тип поля берётся из `AppContainer`."""
    container_source = """
from typing import Any

from src.application.support.docs import UserDocsService
from src.infrastructure.speech.transcriber import WhisperTranscriber

class AppContainer:
    infra_service: WhisperTranscriber
    any_service: Any
    good_service: UserDocsService
"""
    source = """
async def load(container):
    view.infra = container.infra_service
    view.any = container.any_service
    view.docs = container.good_service
"""
    annotations, imports = _container_surface(container_source)

    assert _ui_container_offenders_for(source, annotations, imports) == ['infra_service', 'any_service']


def test_ui_container_recognizes_optional_application_services_without_allowing_adapters() -> None:
    """В AST операнд None имеет вид Constant, но сам по себе фасадом не является."""
    imports = {'Service': 'src.application.triggers.UserTriggerService', 'Repo': 'src.infrastructure.Repo'}
    assert _ui_container_annotation_allowed('Service | None', imports)
    assert _ui_container_annotation_allowed('None | Service', imports)
    assert not _ui_container_annotation_allowed('None', imports)
    assert not _ui_container_annotation_allowed('Repo | None', imports)
    assert not _ui_container_annotation_allowed('Service | Repo | None', imports)
    assert not _ui_container_annotation_allowed('Service | Any | None', imports)


def test_ui_container_contract_rejects_unknown_and_domain_port_fields() -> None:
    """Неизвестное поле и доменный порт под `_service` не считаются фасадом UI."""
    container_source = """
from src.application.support.docs import UserDocsService
from src.domain.ports import UserRepositoryPort

class AppContainer:
    good_service: UserDocsService
    repo_service: UserRepositoryPort
"""
    source = """
async def load(container):
    view.repo = container.repo_service
    view.missing = container.missing_service
"""
    annotations, imports = _container_surface(container_source)

    assert _ui_container_offenders_for(source, annotations, imports) == ['repo_service', 'missing_service']


def test_ui_container_extractor_catches_aliased_import_from_container_module() -> None:
    """`from src.bootstrap.container import get_app_container as gc` — тот же getter."""
    source = """
from src.bootstrap.container import get_app_container as gc


async def load(view: HistoryView) -> None:
    view.user = await gc().user_repo.get(view.user_id)
"""

    assert _ui_container_offenders(source) == ['user_repo']


def test_ui_container_extractor_catches_imported_factory() -> None:
    """Импортированная `create_app_container` порождает контейнер, как getter."""
    source = """
from src.bootstrap import create_app_container


async def load(view: HistoryView) -> None:
    container = create_app_container()
    view.user = await container.user_repo.get(view.user_id)
"""

    assert _ui_container_offenders(source) == ['user_repo']


def test_ui_container_extractor_catches_attribute_factory() -> None:
    """`sb.create_app_container()` в атрибутной форме тоже порождает контейнер."""
    source = """
import src.bootstrap as sb


async def load(view: HistoryView) -> None:
    view.user = await sb.create_app_container().user_repo.get(view.user_id)
"""

    assert _ui_container_offenders(source) == ['user_repo']


def test_ui_container_extractor_catches_getter_object_alias() -> None:
    """`X = get_app_container` сохраняет источник контейнера для `X()`."""
    source = """
from src.bootstrap import get_app_container

_resolve = get_app_container


async def load(view: HistoryView) -> None:
    view.user = await _resolve().user_repo.get(view.user_id)
"""

    assert _ui_container_offenders(source) == ['user_repo']


def test_ui_container_extractor_fails_closed_on_dynamic_getattr() -> None:
    """`getattr(container, name)` без константы нельзя проверить — это нарушение."""
    source = """
from src.bootstrap import get_app_container


async def load(view: HistoryView, field: str) -> None:
    container = get_app_container()
    view.value = getattr(container, field)
"""

    assert _ui_container_offenders(source) == ['<dynamic>']


def test_entrypoint_lifecycle_extractor_catches_pool_and_adapter() -> None:
    """Синтетический entrypoint с пулом и адаптером нарушает контракт."""
    source = """
from psycopg_pool import AsyncConnectionPool

from src.infrastructure.persistence import PostgresUserRepository


async def main() -> None:
    pool = AsyncConnectionPool(conninfo='')
    repo = PostgresUserRepository(pool=pool)
"""

    assert _entrypoint_lifecycle_offenses(source) == [
        'AsyncConnectionPool (строка 8)',
        'PostgresUserRepository (строка 9)',
    ]


def test_entrypoint_lifecycle_extractor_resolves_import_aliases() -> None:
    """Алиас импорта не скрывает конструктор: сравнивается оригинальное имя."""
    source = """
from psycopg_pool import AsyncConnectionPool as Pool
from src.infrastructure.persistence import PostgresUserRepository as UserRepo


async def main() -> None:
    pool = Pool(conninfo='')
    repo = UserRepo(pool=pool)
"""

    assert _entrypoint_lifecycle_offenses(source) == [
        'AsyncConnectionPool (строка 7)',
        'PostgresUserRepository (строка 8)',
    ]


def test_bootstrap_entrypoints_do_not_create_pools_or_adapters() -> None:
    """Entrypoint берёт готовый контейнер, а не создаёт пул и адаптеры сам.

    Пул и Postgres-адаптеры принадлежат composition root: entrypoint, открывший
    собственный пул, становится вторым владельцем жизненного цикла и может
    закрыть соединения, которыми ещё пользуется контейнер. `AsyncConnection` —
    то же нарушение на уровне одного соединения. Allow-list пуст: исключений
    для entrypoints нет.
    """
    offenders: list[str] = []
    for py_file in Path('src/bootstrap/entrypoints').glob('*.py'):
        for offense in _entrypoint_lifecycle_offenses(py_file.read_text(encoding='utf-8')):
            offenders.append(f'{py_file}: {offense}')

    assert not offenders, f'Entrypoint создаёт инфраструктуру сам: {sorted(offenders)}'


def test_concrete_adapters_satisfy_domain_and_application_protocols() -> None:
    """Адаптеры из `AppContainer` проходят `@runtime_checkable` `Protocol`.

    `isinstance` проверяет структурное наличие членов протокола, а не сигнатуры
    методов. Поэтому здесь же исполняется статическая проба присваивания
    адаптеров переменным типа порта, а конформность сигнатур доказывает
    `make typecheck` (`ty check src tests scripts devtools/audit devtools/sync`).
    """
    container = build_test_container()

    assert isinstance(container.user_repo, UserRepositoryPort)
    assert isinstance(container.user_repo, IdentityUserRepositoryPort)
    assert isinstance(container.registry, AgentRegistryPort)
    assert isinstance(container.auth_service, AuthPort)
    assert isinstance(container.auth_service, SessionAuthPort)
    assert isinstance(container.transcription_service, SpeechTranscriptionService)
    assert isinstance(container.memory_store, DeclarativeMemoryStorePort)
    assert isinstance(container.user_agent_provider, AgentRuntimeCachePort)
    assert isinstance(container.user_mcp_service, UserMCPMutationPort)
    assert container.persistence_handle is not None
    assert container.registry.default_checkpointer is container.persistence_handle.checkpointer
    assert container.registry.default_store is container.persistence_handle.store
    assert isinstance(RegistryRunExecutor(registry=container.registry), RunExecutorPort)
    assert isinstance(RegistryRunExecutor(registry=container.registry), RunSteeringPort)
    _static_adapter_conformance(container)


def test_domain_layer_imports_only_stdlib_and_domain() -> None:
    """Пакет `src/domain/` импортирует только stdlib и собственный слой."""
    offenders: list[str] = []
    for py_file in Path('src/domain').rglob('*.py'):
        for module in _disallowed_layer_imports(py_file.read_text(encoding='utf-8'), 'domain'):
            offenders.append(f'{py_file}: {module}')

    assert not offenders, f'Запрещённые импорты в domain: {sorted(offenders)}'


def test_application_layer_imports_only_stdlib_domain_and_application() -> None:
    """Пакет `src/application/` не тянет внешние фреймворки и адаптеры."""
    offenders: list[str] = []
    for py_file in Path('src/application').rglob('*.py'):
        for module in _disallowed_layer_imports(py_file.read_text(encoding='utf-8'), 'application'):
            offenders.append(f'{py_file}: {module}')

    assert not offenders, f'Запрещённые импорты в application: {sorted(offenders)}'


def test_layer_allowlist_rejects_pydantic_and_foreign_imports() -> None:
    """Allowlist ловит внешний пакет в ядре, включая TYPE_CHECKING и динамический импорт."""
    domain_source = """
from __future__ import annotations
import re
from pydantic import BaseModel
from src.application.errors import InvalidCommandError
"""
    application_source = """
from __future__ import annotations
from typing import TYPE_CHECKING
import pydantic

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel
    from src.infrastructure.logging import get_logger

def load():
    import importlib
    return importlib.import_module('httpx')
"""

    assert sorted(_disallowed_layer_imports(domain_source, 'domain')) == [
        'pydantic',
        'src.application.errors',
    ]
    assert sorted(_disallowed_layer_imports(application_source, 'application')) == [
        'httpx',
        'langchain_core.language_models',
        'pydantic',
        'src.infrastructure.logging',
    ]


def test_layer_allowlist_keeps_stdlib_and_declared_layers() -> None:
    """Stdlib и разрешённые внутренние пакеты не считаются нарушением."""
    source = """
from __future__ import annotations
import asyncio
from src.domain.goal import Goal
from src.application.errors import InvalidCommandError
"""

    assert _disallowed_layer_imports(source, 'application') == []
    assert _disallowed_layer_imports(source, 'domain') == ['src.application.errors']


def _application_module_name(py_file: Path) -> str:
    """Вернуть полное имя модуля `src.application.*` по пути файла.

    `__init__.py` соответствует пакету, а не отдельному модулю: иначе импорты
    вида `src.application.runs` не находят узел графа и циклы через пакеты
    остаются незамеченными.
    """
    parts = list(py_file.relative_to('src').with_suffix('').parts)
    if parts and parts[-1] == '__init__':
        parts.pop()
    return '.'.join(('src', *parts))


def _application_import_graph() -> dict[str, set[str]]:
    """Собрать граф внутренних импортов `src.application`."""
    graph: dict[str, set[str]] = {}
    for py_file in Path('src/application').rglob('*.py'):
        imported = _imported_modules(py_file.read_text(encoding='utf-8'))
        graph[_application_module_name(py_file)] = {
            module for module in imported if module == 'src.application' or module.startswith('src.application.')
        }
    return graph


def _resolve_application_module(module: str, graph: dict[str, set[str]]) -> str | None:
    """Сопоставить импорт с модулем графа, отбрасывая хвосты пакетов."""
    parts = module.split('.')
    while parts:
        candidate = '.'.join(parts)
        if candidate in graph:
            return candidate
        parts.pop()
    return None


def _application_edges(graph: dict[str, set[str]]) -> dict[str, set[str]]:
    """Построить рёбра между модулями `src.application` без внешних импортов."""
    edges: dict[str, set[str]] = {}
    for module, imports in graph.items():
        targets: set[str] = set()
        for imported in imports:
            resolved = _resolve_application_module(imported, graph)
            if resolved is not None and resolved != module:
                targets.add(resolved)
        edges[module] = targets
    return edges


def _find_import_cycles(edges: dict[str, set[str]]) -> list[list[str]]:
    """Найти циклы обходом в глубину."""
    visiting: set[str] = set()
    visited: set[str] = set()
    stack: list[str] = []
    cycles: list[list[str]] = []

    def visit(module: str) -> None:
        visiting.add(module)
        stack.append(module)
        for target in sorted(edges.get(module) or ()):
            if target in visiting:
                cycles.append([*stack[stack.index(target) :], target])
            elif target not in visited:
                visit(target)
        stack.pop()
        visiting.remove(module)
        visited.add(module)

    for module in sorted(edges):
        if module not in visited:
            visit(module)
    return cycles


def _application_import_cycles() -> list[list[str]]:
    """Найти циклы импорта внутри `src.application` по AST."""
    return _find_import_cycles(_application_edges(_application_import_graph()))


def test_application_has_no_import_cycles() -> None:
    """Модули `src.application` не образуют циклов импорта."""
    assert _application_module_name(Path('src/application/__init__.py')) == 'src.application'
    assert _application_module_name(Path('src/application/runs/__init__.py')) == 'src.application.runs'

    cycles = _application_import_cycles()

    assert not cycles, f'Циклы импорта в application: {cycles}'


#: Type-first фасады `src.application`, удалённые как мёртвый совместимый слой.
_REMOVED_APPLICATION_PACKAGES: tuple[str, ...] = ('dto', 'ports', 'use_cases')


def test_application_has_no_type_first_facades() -> None:
    """В `src.application` нет type-first фасадов `dto`/`ports`/`use_cases`.

    Фасады были совместимыми реэкспортами без внешних потребителей: они
    дублировали канонические модули возможностей и порождали циклы импорта через
    пакетные `__init__`. Канонический путь — модуль возможности
    (`src.application.<capability>.<module>`).
    """
    removed = tuple(f'src.application.{suffix}' for suffix in _REMOVED_APPLICATION_PACKAGES)
    for suffix in _REMOVED_APPLICATION_PACKAGES:
        assert not (Path('src/application') / suffix).exists(), f'Каталог {suffix} должен быть удалён'

    offenders: list[str] = []
    ignored_parts = frozenset({'__pycache__', '.venv', 'node_modules', '.git', 'site-packages'})
    for root in ('src', 'tests', 'scripts', 'devtools'):
        for py_file in Path(root).rglob('*.py'):
            if ignored_parts.intersection(py_file.parts):
                continue
            for module in _imported_modules(py_file.read_text(encoding='utf-8')):
                if any(module == prefix or module.startswith(f'{prefix}.') for prefix in removed):
                    offenders.append(f'{py_file}: {module}')

    assert not offenders, f'Импорты через удалённые фасады: {sorted(offenders)}'


def test_application_layer_does_not_import_ui_or_infrastructure() -> None:
    """Пакет `src/application/` не зависит от UI-адаптеров или `src/infrastructure/`."""
    forbidden = ('reflex', 'src.ui_reflex', 'src.infrastructure', 'src.agent_core', 'src.bootstrap')
    offenders: list[str] = []
    for py_file in Path('src/application').rglob('*.py'):
        for module in _imported_modules(py_file.read_text(encoding='utf-8')):
            if any(module == prefix or module.startswith(f'{prefix}.') for prefix in forbidden):
                offenders.append(f'{py_file}: {module}')

    assert not offenders, f'Нарушение границы Application Layer: {sorted(offenders)}'


def test_layers_follow_dependency_matrix() -> None:
    """Каждый слой импортирует только разрешённые внутренние зависимости."""
    offenders: list[str] = []
    for py_file in Path('src').rglob('*.py'):
        if py_file.relative_to('src').parts[0] not in _LAYER_MATRIX:
            continue
        offenders.extend(_layer_violations(py_file, py_file.read_text(encoding='utf-8')))

    assert not offenders, f'Нарушение матрицы слоёв: {sorted(offenders)}'


#: Разрешённые зависимости между подпакетами `src/agent_core` на уровне модуля.
#: Направление фактическое: `registry` знает `agents`, а не наоборот; `skills`
#: стоит ниже `registry`, но сам ни от кого из ядра не зависит.
_AGENT_CORE_MODULE_EDGES: dict[str, frozenset[str]] = {
    'agents': frozenset({'agent_tracing', 'harness', 'models', 'prompts'}),
    'harness': frozenset({'models'}),
    'prompts': frozenset({'agent_tracing'}),
    'registry': frozenset({'agents', 'harness', 'memory', 'prompts', 'skills'}),
}

#: Ленивые импорты между подпакетами: разрешены только как разрыв цикла;
#: после удаления sync-делегирования и prompt-overrides их нет.
_AGENT_CORE_LAZY_EDGES: dict[str, frozenset[str]] = {}

_AGENT_CORE_ROOT = Path('src/agent_core')


def _agent_core_package(py_file: Path) -> str | None:
    """Вернуть подпакет `src/agent_core`, к которому относится файл.

    Файлы в корне пакета (`__init__.py`) рёбер не дают: они только реэкспорт.
    """
    relative = py_file.relative_to(_AGENT_CORE_ROOT)
    return relative.parts[0] if len(relative.parts) > 1 else None


class _ModuleLevelImportCollector(ast.NodeVisitor):
    """Собрать импорты, которые выполняются при загрузке модуля.

    Тела функций и лямбд пропускаются: ленивый импорт — отдельный класс ребра,
    иначе разрыв цикла выглядел бы обычной зависимостью.
    """

    def __init__(self) -> None:
        self.modules: list[str] = []

    def visit_Import(self, node: ast.Import) -> None:
        self.modules.extend(alias.name for alias in node.names)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module and node.level == 0:
            self.modules.append(node.module)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        return

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        return

    def visit_Lambda(self, node: ast.Lambda) -> None:
        return


def _agent_core_target(module: str, package: str) -> str | None:
    """Вернуть подпакет ядра из имени импортируемого модуля."""
    parts = module.split('.')
    if len(parts) < 3 or parts[:2] != ['src', 'agent_core']:
        return None
    target = parts[2]
    return target if target != package else None


def _agent_core_edges(*, deferred: bool) -> dict[str, set[str]]:
    """Построить рёбра между подпакетами `src/agent_core`.

    Args:
        deferred: `False` — только импорты уровня модуля; `True` — только
            импорты внутри функций и методов.
    """
    edges: dict[str, set[str]] = {}
    for py_file in _AGENT_CORE_ROOT.rglob('*.py'):
        package = _agent_core_package(py_file)
        if package is None:
            continue
        source = py_file.read_text(encoding='utf-8')
        collector = _ModuleLevelImportCollector()
        collector.visit(ast.parse(source))
        modules = (
            [module for module in _imported_modules(source) if module not in collector.modules]
            if deferred
            else collector.modules
        )
        targets = {target for module in modules if (target := _agent_core_target(module, package)) is not None}
        if targets:
            edges.setdefault(package, set()).update(targets)
    return edges


def test_agent_core_dependency_direction_is_explicit() -> None:
    """Подпакеты ядра импортируют только разрешённые направления.

    `registry` зависит от `agents`, а не наоборот; `prompts` видит
    `agents.settings` только лениво, поэтому цикл не попадает в граф уровня
    модуля. Новое ребро или новый ленивый обход обязаны быть внесены в таблицы
    явно — иначе эта проверка краснеет.
    """
    module_edges = _agent_core_edges(deferred=False)
    lazy_edges = _agent_core_edges(deferred=True)

    assert module_edges == {name: set(targets) for name, targets in _AGENT_CORE_MODULE_EDGES.items()}
    assert lazy_edges == {name: set(targets) for name, targets in _AGENT_CORE_LAZY_EDGES.items()}
    assert not _find_import_cycles(module_edges), 'цикл импорта на уровне модуля в src/agent_core'


def test_reflex_is_imported_only_by_ui_reflex() -> None:
    """`reflex` допустим только в презентационном адаптере `src/ui_reflex`.

    Новый UI переиспользует application-контракты, а не тянет
    фреймворк в домен/приложение/инфраструктуру.
    """
    allowed_root = Path('src/ui_reflex')
    offenders: list[str] = []
    for py_file in Path('src').rglob('*.py'):
        if py_file.is_relative_to(allowed_root):
            continue
        for module in _imported_modules(py_file.read_text(encoding='utf-8')):
            if module.split('.')[0] == 'reflex':
                offenders.append(str(py_file))

    assert not offenders, f'reflex импортируется вне src/ui_reflex: {sorted(set(offenders))}'


def test_ui_reflex_uses_application_contracts_not_adapters() -> None:
    """UI не импортирует домен, agent_core и persistence-адаптеры напрямую."""
    offenders: list[str] = []
    for py_file in Path('src/ui_reflex').rglob('*.py'):
        offenders.extend(_layer_violations(py_file, py_file.read_text(encoding='utf-8')))

    assert not offenders, f'UI обходит application-контракты: {sorted(offenders)}'


def test_ui_reflex_uses_only_application_container_surface() -> None:
    """UI обращается к контейнеру только за use case, запросами и сервисами.

    Импорт `src.bootstrap` сам по себе не ломает границу: ломает доступ к полям
    адаптеров. Репозитории, прокси, политики, credential-store и координатор —
    внутренние детали; их чтение из UI пришлось бы повторять в CLI или API.
    """
    offenders: list[str] = []
    for py_file in Path('src/ui_reflex').rglob('*.py'):
        for attribute in _ui_container_offenders(py_file.read_text(encoding='utf-8')):
            offenders.append(f'{py_file}: {attribute}')

    assert not offenders, f'UI читает внутренние поля контейнера: {sorted(set(offenders))}'


def test_internal_mcp_gateway_has_no_network_or_process_transport_imports() -> None:
    """Внутренний in-process шлюз не тянет сеть, сокеты, subprocess и MCP SDK."""
    source = Path('src/agent_core/mcp/internal.py').read_text(encoding='utf-8')
    forbidden_roots = {'socket', 'subprocess', 'http', 'httpx', 'aiohttp', 'requests', 'mcp', 'uvicorn', 'starlette'}
    offenders = sorted(
        module
        for module in _imported_modules(source)
        if module.split('.')[0] in forbidden_roots or module.startswith('src.infrastructure.mcp')
    )

    assert offenders == [], f'запрещённые импорты внутреннего шлюза: {offenders}'


def test_internal_mcp_gateway_is_not_public_container_surface() -> None:
    """`AppContainer` не отдаёт внутренний шлюз как прикладную поверхность UI/API."""
    annotations = _app_container_annotations(Path('src/bootstrap/container.py').read_text(encoding='utf-8'))

    assert not [name for name in annotations if 'internal_mcp' in name]


def test_no_private_deepagents_imports() -> None:
    """Продакшн-код не импортирует приватные модули `deepagents._*`."""
    offenders = [
        f'{py_file}: {module}'
        for py_file in Path('src').rglob('*.py')
        for module in _imported_modules(py_file.read_text(encoding='utf-8'))
        if module.startswith('deepagents._')
    ]

    assert not offenders, f'приватные импорты deepagents: {sorted(set(offenders))}'


def test_no_private_langchain_retry_imports() -> None:
    """Продакшн-код не импортирует приватный `langchain.agents.middleware._retry`."""
    offenders = [
        str(py_file)
        for py_file in Path('src').rglob('*.py')
        for module in _imported_modules(py_file.read_text(encoding='utf-8'))
        if module == 'langchain.agents.middleware._retry'
    ]

    assert not offenders, f'приватный retry-модуль LangChain: {sorted(offenders)}'


def test_no_empty_directories() -> None:
    """Каждая директория в src/ содержит хотя бы один файл."""
    dead: list[str] = []
    for directory in Path('src').rglob('*'):
        if directory.is_dir() and '__pycache__' not in directory.parts:
            py_files = list(directory.glob('*.py'))
            if not py_files and not list(directory.iterdir()):
                dead.append(str(directory))
    assert not dead, f'Пустые директории без файлов: {dead}'


def test_ui_identity_detector_allows_server_principal_sources() -> None:
    """Identity из `_principal()`, `PrincipalState` и `principal(request)` — не нарушение."""
    source = """
async def handler(state, request) -> None:
    user_id = await state._principal()
    await state.container.accept_turn_use_case.execute(user_id=user_id)
    principal_state = await state.get_state(PrincipalState)
    await state.container.list_runs_query.execute(user_id=principal_state.user_id)
    server_user = principal(request).user_id
    await state.container.list_runs_query.execute(user_id=server_user)
"""

    assert _client_identity_offenses(source) == []


def test_ui_identity_detector_rejects_spoofed_principal_call() -> None:
    """`principal(payload)` не считается проверенным источником identity."""
    source = """
async def handler(payload) -> None:
    await container.use_case.execute(user_id=principal(payload).user_id)
"""

    assert _client_identity_offenses(source) == ['user_id=principal(payload).user_id']


def test_ui_identity_detector_rejects_attribute_principal_call() -> None:
    """`obj.principal(request)` — не голый `principal(request)` и не доверяется."""
    source = """
async def handler(request) -> None:
    await container.use_case.execute(user_id=obj.principal(request).user_id)
"""

    assert _client_identity_offenses(source) == ['user_id=obj.principal(request).user_id']


def test_ui_identity_detector_rejects_event_payload_source() -> None:
    """`event.payload` остаётся клиентским вводом, даже рядом с доверенным вызовом."""
    source = """
async def handler(request, event) -> None:
    await container.use_case.execute(user_id=principal(request).user_id)
    await container.use_case.execute(user_id=event.payload['userId'])
"""

    assert _client_identity_offenses(source) == ["user_id=event.payload['userId']"]


def test_ui_identity_detector_flags_client_sources() -> None:
    """Nested payload, `event.payload` и производные имена — нарушение."""
    source = """
async def handler(state, *, payload, event, form_data) -> None:
    user_id = payload.get('user', {}).get('id')
    await state.container.accept_turn_use_case.execute(user_id=user_id)
    await state.container.rate_assistant_message_use_case.execute(
        user_id=payload.get('user', {}).get('id'),
    )
    await state.container.list_runs_query.execute(user_id=event.payload['userId'])
    await state.container.list_notifications_query.execute(user_id=form_data['owner'])
    uid = str(payload['uid'])
    await state.container.list_pending_proposals_query.execute(user_id=uid)
"""

    assert sorted(_client_identity_offenses(source)) == sorted(
        [
            'user_id=user_id',
            "user_id=payload.get('user', {}).get('id')",
            "user_id=event.payload['userId']",
            "user_id=form_data['owner']",
            'user_id=uid',
        ]
    )


def test_ui_never_uses_dev_principal_or_client_user_id() -> None:
    """UI получает principal только из `PrincipalState`, не из env/payload."""
    offenders: list[str] = []
    for py_file in Path('src/ui_reflex').rglob('*.py'):
        text = py_file.read_text(encoding='utf-8')
        if 'DEV_USER_ID' in text or 'SISYPHUS_REFLEX_USER_ID' in text:
            offenders.append(str(py_file))
        if re.search(r"payload\s*\.\s*get\s*\(\s*['\"]user_id['\"]", text):
            offenders.append(f'{py_file}: client user_id')
        if re.search(r"payload\s*\[\s*['\"]user_id['\"]\s*\]", text):
            offenders.append(f'{py_file}: client user_id')
        offenders.extend(f'{py_file}: {offense}' for offense in _client_identity_offenses(text))
    assert not offenders, f'UI использует недоверенный principal: {sorted(set(offenders))}'


def test_persistence_inmemory_and_proxy_budget_does_not_grow() -> None:
    """WP2.2: бюджет `InMemory*` и прокси может только сокращаться.

    Списки фиксируют текущее состояние до миграции на единственный
    PostgreSQL-адаптер. Новый класс в `src/infrastructure/persistence` требует
    явного решения: добавить PG-адаптер, а не третью реализацию семантики.
    """
    found_in_memory: set[str] = set()
    found_proxies: set[str] = set()
    for py_file in Path('src/infrastructure/persistence').rglob('*.py'):
        if '__pycache__' in str(py_file):
            continue
        text = py_file.read_text(encoding='utf-8')
        found_in_memory.update(re.findall(r'^class (InMemory\w+)', text, re.MULTILINE))
        found_proxies.update(re.findall(r'^class (\w*Proxy)\b', text, re.MULTILINE))
    expected_in_memory: set[str] = set()
    expected_proxies: set[str] = set()
    assert found_in_memory == expected_in_memory, (
        'Новый InMemory-адаптер запрещён: нужен PostgreSQL-порт. '
        f'Добавлены: {sorted(found_in_memory - expected_in_memory)}; '
        f'удалены: {sorted(expected_in_memory - found_in_memory)}'
    )
    assert found_proxies == expected_proxies, (
        'Новый прокси запрещён: backend выбирается до сборки runtime. '
        f'Добавлены: {sorted(found_proxies - expected_proxies)}; '
        f'удалены: {sorted(expected_proxies - found_proxies)}'
    )


def test_every_postgres_adapter_has_integration_coverage() -> None:
    """Новый PG-адаптер обязан попасть в интеграционный контур.

    Правило WP2.3: одна реализация хранилища — порт, PG-адаптер, запись в
    каталоге и интеграционный тест. Каталог и миграции проверяет
    `test_db_catalog.py`; здесь фиксируется последний шаг — адаптер без
    вызова конструктора в AST `tests/integration` не считается принятым.
    """
    adapter_files = Path('src/infrastructure/persistence').rglob('*.py')
    integration_files = Path('tests/integration').glob('*.py')
    missing = missing_integration_adapters(
        read_sources(adapter_files),
        read_sources(integration_files),
    )

    assert not missing, f'PG-адаптеры без интеграционного покрытия: {missing}'


def test_tests_do_not_import_inmemory_from_production_persistence() -> None:
    """Тестовые двойники берутся из `tests.support.storage`, не из `src`.

    Это шов среза 5a: production-пакет перестаёт быть точкой входа для
    in-memory-адаптеров, поэтому новый тест не может снова привязаться к нему.
    """
    offenders: set[str] = set()
    for py_file in Path('tests').rglob('*.py'):
        path = py_file.as_posix()
        if 'tests/support/' in path or '__pycache__' in path:
            continue
        tree = ast.parse(py_file.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.module:
                continue
            if node.module != 'src.infrastructure.persistence' and not node.module.startswith(
                'src.infrastructure.persistence.'
            ):
                continue
            if any(alias.name.startswith('InMemory') for alias in node.names):
                offenders.add(path)

    assert not offenders, f'Импорт InMemory из production-пакета: {sorted(offenders)}'


def test_test_support_is_not_imported_by_production_or_integration() -> None:
    """Тестовые двойники не протекают в src, integration, scripts и devtools.

    Единственное исключение — parity-контур портов: он по определению сравнивает
    InMemory-двойник с PostgreSQL-адаптером, и без двойника проверка теряет
    предмет. Исключение узкое (только parity-модули), поэтому остальные
    integration-тесты по-прежнему доказывают только production-путь.
    """
    offenders: set[str] = set()
    for root in ('src', 'tests/integration', 'scripts', 'devtools'):
        for py_file in Path(root).rglob('*.py'):
            path = py_file.as_posix()
            if '__pycache__' in path or path in _PARITY_PORT_TESTS:
                continue
            tree = ast.parse(py_file.read_text(encoding='utf-8'))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith('tests.support'):
                    offenders.add(path)
                if isinstance(node, ast.Import) and any(alias.name.startswith('tests.support') for alias in node.names):
                    offenders.add(path)

    assert not offenders, f'Импорт tests.support вне тестового контура: {sorted(offenders)}'


def test_no_late_binding_symbols_outside_tests() -> None:
    """`bind_run_storage` и `.use(...)` не должны оставаться в runtime-коде."""
    offenders: set[str] = set()
    for py_file in Path('src').rglob('*.py'):
        path = py_file.as_posix()
        if '__pycache__' in path:
            continue
        tree = ast.parse(py_file.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name) and node.id == 'bind_run_storage':
                offenders.add(path)
            if isinstance(node, ast.Attribute) and node.attr == 'bind_run_storage':
                offenders.add(path)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'use':
                offenders.add(path)

    assert not offenders, f'Позднее связывание осталось в runtime: {sorted(offenders)}'


#: Общие имена чужих объектов/потоков/кэшей, а не уникальная способность `*Port`:
#: строковая проба по ним не доказывает зависимость от порта.
_AMBIGUOUS_PROBE_CAPABILITIES: frozenset[str] = frozenset({'aclose', 'get', 'invalidate', 'status'})


def test_no_string_probe_of_declared_port_capability() -> None:
    """Способность порта не проверяется строкой: `isinstance` или параметр сборки.

    `getattr(executor, 'inject_messages', None)` переживает переименование
    метода: ty строку не видит, и исполнитель молча теряет доставку. Проверка
    ловит `getattr`/`hasattr` по имени, объявленному портом, кроме имён из
    `_AMBIGUOUS_PROBE_CAPABILITIES`, где строка адресует не порт. Каталог портов
    и их способностей — общий AST-разбор `test_protocol_contracts`.
    """
    capabilities = {
        capability for declaration in _ast_declared_ports().values() for capability in declaration.capabilities
    }
    probed = capabilities - _AMBIGUOUS_PROBE_CAPABILITIES
    offenders: list[str] = []
    for py_file in Path('src').rglob('*.py'):
        if '__pycache__' in py_file.parts:
            continue
        for node in ast.walk(ast.parse(py_file.read_text(encoding='utf-8'))):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
                continue
            if node.func.id not in {'getattr', 'hasattr'} or len(node.args) < 2:
                continue
            probed_name = node.args[1]
            if isinstance(probed_name, ast.Constant) and probed_name.value in probed:
                offenders.append(f'{py_file.as_posix()}:{node.lineno} {node.func.id}(..., {probed_name.value!r})')

    assert not offenders, f'Способность порта проверяется строкой: {sorted(offenders)}'


def _api_sources() -> list[tuple[Path, str]]:
    """Модули HTTP-границы `/api/v1`."""
    return [
        (py_file, py_file.read_text(encoding='utf-8'))
        for py_file in Path('src/ui_reflex/api').rglob('*.py')
        if '__pycache__' not in py_file.parts
    ]


def test_ui_reflex_api_uses_only_application_container_surface() -> None:
    """`api/` читает только прикладные операции контейнера, как и остальной UI."""
    offenders: list[str] = []
    for py_file, source in _api_sources():
        offenders.extend(f'{py_file}: {attribute}' for attribute in _ui_container_offenders(source))

    assert not offenders, f'API читает внутренние поля контейнера: {sorted(set(offenders))}'


_FORBIDDEN_API_IMPORTS: tuple[str, ...] = (
    'src.domain',
    'src.infrastructure.persistence',
    'reflex',
    'langchain',
    'langgraph',
    'deepagents',
    'psycopg',
    'asyncpg',
)


def test_api_modules_do_not_import_domain_or_persistence() -> None:
    """HTTP-граница не тянет домен, persistence, ORM и LLM-фреймворки.

    API — тонкий адаптер: он видит application-контракты, composition root и
    конфиг/логи, а не SQL и не объекты рантайма.
    """
    offenders: list[str] = []
    for py_file, source in _api_sources():
        for module in _imported_modules(source):
            if module.startswith(_FORBIDDEN_API_IMPORTS) or (
                module.startswith('src.infrastructure')
                and not module.startswith(('src.infrastructure.config', 'src.infrastructure.logging'))
            ):
                offenders.append(f'{py_file}: {module}')

    assert not offenders, f'API импортирует запрещённый слой: {sorted(offenders)}'


def test_api_modules_do_not_import_reflex() -> None:
    """API-слой не зависит от Reflex: ASGI-тесты и CLI-профиль остаются лёгкими."""
    offenders: list[str] = [
        str(py_file)
        for py_file, source in _api_sources()
        for module in _imported_modules(source)
        if module.split('.')[0] == 'reflex'
    ]

    assert not offenders, f'API импортирует reflex: {sorted(set(offenders))}'
