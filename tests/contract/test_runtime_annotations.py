"""Контракт рантайм-аннотаций UI: фреймворк резолвит их уже после импорта.

Reflex 0.11.0 собирает приложение и обрабатывает события, вызывая
`get_type_hints()` на обработчиках (`EventHandler._get_type_hints`). Имя,
импортированное только внутри `if TYPE_CHECKING:`, в рантайме отсутствует:
`get_type_hints()` бросает `NameError`, `EventHandler._get_type_hints()` молча
возвращает `{}`, и дальше ломается конкретный сценарий — upload-обработчик не
находит `list[rx.UploadFile]` и отвечает 500, async-генераторы падают на
неразрешённом `AsyncIterator`.

Проверка идёт на двух уровнях: фактический рантайм после импорта модулей
состояний и статический разбор `@rx.event`-обработчиков. Первый ловит любую
причину неразрешимой аннотации, второй — именно `TYPE_CHECKING`-импорт, даже
если до конкретного обработчика рантайм ещё не дошёл.
"""

from __future__ import annotations

import ast
import builtins
import functools
import importlib
import inspect
from pathlib import Path
from typing import TYPE_CHECKING, Any, get_args, get_origin

import pytest
import reflex as rx

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

_REPO_ROOT = Path(__file__).resolve().parents[2]
_UI_ROOT = _REPO_ROOT / 'src' / 'ui_reflex'

#: Модули, где объявлены подклассы `rx.State`. Импорт обязателен: без него
#: `rx.State.__subclasses__()` не знает о состояниях UI.
_STATE_MODULES: tuple[str, ...] = (
    'src.ui_reflex.auth.state',
    'src.ui_reflex.chat.share_state',
    'src.ui_reflex.chat.state',
    'src.ui_reflex.i18n.state',
    'src.ui_reflex.workspace.state',
)

#: Контракт с Reflex 0.11.0: `_get_type_hints` — приватный API `EventHandler`;
#: при обновлении фреймворка пересмотреть вместе с версией `reflex`.
_UPLOAD_PARAM_RESOLVER = 'resolve_upload_handler_param'


def _import_state_modules() -> None:
    """Зарегистрировать подклассы `rx.State` из модулей UI."""
    for module_name in _STATE_MODULES:
        importlib.import_module(module_name)


def _iter_state_classes() -> Iterator[type[Any]]:
    """Обойти всё дерево подклассов `rx.State`, включая наследников наследников."""
    pending: list[type[Any]] = [rx.State]
    seen: set[type[Any]] = set()
    while pending:
        current = pending.pop()
        for subclass in current.__subclasses__():
            if subclass in seen:
                continue
            seen.add(subclass)
            pending.append(subclass)
            yield subclass


def _ui_state_classes() -> list[type[Any]]:
    """Состояния, объявленные в `src/ui_reflex`, в стабильном порядке."""
    return sorted(
        (cls for cls in _iter_state_classes() if cls.__module__.startswith('src.ui_reflex')),
        key=lambda cls: (cls.__module__, cls.__name__),
    )


def _handler_target(handler: Any) -> Any | None:
    """Функция обработчика: `partial` разворачивается до исходного callable."""
    fn = handler.fn
    if fn is None:
        return None
    if isinstance(fn, functools.partial):
        return fn.func
    return fn


def _source_location(obj: Any) -> str:
    """`путь:строка` для объекта или его класса: так ошибка читается без поиска."""
    source = inspect.getsourcefile(obj)
    if source is None:
        return '<unknown>:0'
    try:
        path = Path(source).resolve().relative_to(_REPO_ROOT)
    except ValueError:
        path = Path(source)
    try:
        line = inspect.getsourcelines(obj)[1]
    except (OSError, TypeError):
        line = 0
    return f'{path.as_posix()}:{line}'


def _handler_label(state_cls: type[Any], name: str, func: Any) -> str:
    """Подпись обработчика с файлом и строкой для сообщения об ошибке."""
    return f'{_source_location(func)}: {state_cls.__name__}.{name}'


def test_event_handler_annotations_resolve_at_runtime() -> None:
    """Аннотации обработчиков разрешаются после импорта, как при сборке приложения."""
    _import_state_modules()
    violations: list[str] = []

    for state_cls in _ui_state_classes():
        try:
            state_cls._get_type_hints()
        except Exception as exc:  # noqa: BLE001 - любая ошибка резолва ломает сборку приложения
            violations.append(f'{_source_location(state_cls)}: {state_cls.__name__}: {type(exc).__name__}: {exc}')

        for name, handler in state_cls.event_handlers.items():
            func = _handler_target(handler)
            if func is None:
                continue
            declared = getattr(func, '__annotations__', {})
            if not declared:
                continue
            try:
                hints = handler._get_type_hints()
            except Exception as exc:  # noqa: BLE001 - терминальная ошибка контракта, а не ожидаемый отказ
                violations.append(f'{_handler_label(state_cls, name, func)}: {type(exc).__name__}: {exc}')
                continue
            if not hints:
                violations.append(f'{_handler_label(state_cls, name, func)}: hints пусты, объявлены {sorted(declared)}')
                continue
            missing = sorted(set(declared) - set(hints))
            if missing:
                violations.append(f'{_handler_label(state_cls, name, func)}: не разрешены параметры {missing}')

    assert not violations, 'аннотации обработчиков не разрешаются в рантайме:\n' + '\n'.join(violations)


def _upload_resolver() -> Any | None:
    """Резолвер upload-параметра Reflex или `None`, если API недоступен."""
    try:
        module = importlib.import_module('reflex_base.event')
    except ImportError:
        return None
    return getattr(module, _UPLOAD_PARAM_RESOLVER, None)


def _mentions_upload_file(func: Any) -> bool:
    """Аннотация функции упоминает `UploadFile` (строка или реальный тип)."""
    for annotation in getattr(func, '__annotations__', {}).values():
        if isinstance(annotation, str):
            if 'UploadFile' in annotation:
                return True
            continue
        if get_origin(annotation) is list:
            args = get_args(annotation)
            if len(args) == 1 and getattr(args[0], '__name__', '') == 'UploadFile':
                return True
    return False


def test_upload_handlers_resolve_upload_param() -> None:
    """Upload-обработчик отдаёт параметр `list[rx.UploadFile]`, а не 500."""
    _import_state_modules()
    resolver = _upload_resolver()
    if resolver is None:
        pytest.fail(
            f'reflex_base.event.{_UPLOAD_PARAM_RESOLVER} недоступен: API Reflex изменился, '
            'контракт upload-аннотаций нельзя считать проверенным — пересмотрите его '
            'вместе с версией фреймворка',
            pytrace=False,
        )

    violations: list[str] = []
    found: list[str] = []
    for state_cls in _ui_state_classes():
        for name, handler in state_cls.event_handlers.items():
            func = _handler_target(handler)
            if func is None or not _mentions_upload_file(func):
                continue
            found.append(f'{state_cls.__name__}.{name}')
            try:
                resolved = resolver(handler)
            except Exception as exc:  # noqa: BLE001 - отказ резолвера и есть проверяемый дефект
                violations.append(f'{_handler_label(state_cls, name, func)}: {type(exc).__name__}: {exc}')
                continue
            param_name = resolved[0] if isinstance(resolved, tuple) else resolved
            if param_name not in getattr(func, '__annotations__', {}):
                violations.append(
                    f'{_handler_label(state_cls, name, func)}: резолвер вернул {param_name!r}, '
                    'такого параметра нет в аннотациях'
                )

    assert not violations, 'upload-параметр не резолвится:\n' + '\n'.join(violations)


def _is_type_checking(test: ast.expr) -> bool:
    """Условие `TYPE_CHECKING` или `typing.TYPE_CHECKING`."""
    if isinstance(test, ast.Name):
        return test.id == 'TYPE_CHECKING'
    if isinstance(test, ast.Attribute):
        return test.attr == 'TYPE_CHECKING'
    return False


def _imported_names(node: ast.Import | ast.ImportFrom) -> set[str]:
    """Имена, которые импорт связывает в текущем пространстве имён."""
    names: set[str] = set()
    for alias in node.names:
        if alias.name == '*':
            continue
        if alias.asname is not None:
            names.add(alias.asname)
        elif isinstance(node, ast.Import):
            names.add(alias.name.split('.')[0])
        else:
            names.add(alias.name)
    return names


def _assigned_names(node: ast.stmt) -> set[str]:
    """Имена, объявленные присваиванием на уровне модуля или класса."""
    targets: list[ast.expr] = []
    if isinstance(node, ast.Assign):
        targets.extend(node.targets)
    elif isinstance(node, ast.AnnAssign):
        targets.append(node.target)
    names: set[str] = set()
    for target in targets:
        for child in ast.walk(target):
            if isinstance(child, ast.Name):
                names.add(child.id)
    return names


def _module_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Разделить имена модуля на доступные в рантайме и только для проверки типов.

    В `runtime` попадают импорты и объявления вне `if TYPE_CHECKING:`. Вложенные
    функции и классы не разворачиваются: их локальные импорты не участвуют в
    резолве аннотаций обработчика через `__globals__`.
    """
    runtime: set[str] = set()
    type_only: set[str] = set()

    def visit(statements: Sequence[ast.stmt], *, type_checking: bool) -> None:
        for node in statements:
            if isinstance(node, ast.If) and _is_type_checking(node.test):
                visit(node.body, type_checking=True)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                target = type_only if type_checking else runtime
                target.update(_imported_names(node))
            elif isinstance(node, ast.Try) and not type_checking:
                visit(node.body, type_checking=False)
                visit(node.orelse, type_checking=False)
                visit(node.finalbody, type_checking=False)
                for handler in node.handlers:
                    visit(handler.body, type_checking=False)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                target = type_only if type_checking else runtime
                target.add(node.name)
            elif isinstance(node, ast.ClassDef):
                target = type_only if type_checking else runtime
                target.add(node.name)
                target.update(_class_body_names(node.body))
            elif not type_checking:
                runtime.update(_assigned_names(node))
            else:
                type_only.update(_assigned_names(node))

    visit(tree.body, type_checking=False)
    return runtime, type_only


def _class_body_names(body: Sequence[ast.stmt]) -> set[str]:
    """Атрибуты класса: аннотация обработчика может ссылаться на вложенный тип.

    Только непосредственные присваивания в теле класса: локальные имена методов
    к резолву аннотаций через `__globals__` отношения не имеют.
    """
    names: set[str] = set()
    for node in body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            names.update(_assigned_names(node))
    return names


def _annotation_names(node: ast.expr | None) -> set[str]:
    """Имена, встречающиеся в аннотации, включая строковую форму."""
    if node is None:
        return set()
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            names.add(child.id)
        elif isinstance(child, ast.Constant) and isinstance(child.value, str):
            try:
                parsed = ast.parse(child.value, mode='eval')
            except SyntaxError:
                continue
            names.update(_annotation_names(parsed.body))
    return names


def _is_event_decorator(node: ast.expr) -> bool:
    """Декоратор `@rx.event` или `@rx.event(...)`."""
    if isinstance(node, ast.Call):
        return _is_event_decorator(node.func)
    if isinstance(node, ast.Attribute):
        return node.attr == 'event' and isinstance(node.value, ast.Name) and node.value.id == 'rx'
    return isinstance(node, ast.Name) and node.id == 'event'


def _event_functions(tree: ast.Module) -> Iterator[ast.FunctionDef | ast.AsyncFunctionDef]:
    """Все функции модуля с декоратором `@rx.event`."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
            _is_event_decorator(decorator) for decorator in node.decorator_list
        ):
            yield node


def _function_annotation_names(node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Имена из аннотаций аргументов и возврата обработчика."""
    names: set[str] = set()
    arguments = node.args
    for argument in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs):
        names.update(_annotation_names(argument.annotation))
    for variadic in (arguments.vararg, arguments.kwarg):
        if variadic is not None:
            names.update(_annotation_names(variadic.annotation))
    names.update(_annotation_names(node.returns))
    return names


def test_event_annotations_are_imported_at_runtime() -> None:
    """`@rx.event` не ссылается на имена, доступные только при проверке типов."""
    builtin_names = set(dir(builtins))
    violations: list[str] = []
    for path in sorted(_UI_ROOT.rglob('*.py')):
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        runtime, type_only = _module_names(tree)
        type_only -= runtime
        if not type_only:
            continue
        relative = path.relative_to(_REPO_ROOT).as_posix()
        for node in _event_functions(tree):
            for name in sorted(_function_annotation_names(node) & type_only):
                if name in builtin_names:
                    continue
                violations.append(f'{relative}:{node.lineno}: {name}')

    assert not violations, 'обработчик ссылается на TYPE_CHECKING-имя:\n' + '\n'.join(violations)
