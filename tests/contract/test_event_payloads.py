"""Контракт payload событий: ключи потребителей входят в схему своего `kind`.

Проекция читает payload по строковым ключам. Опечатка или переименование поля
не падает: карточка просто остаётся пустой. Тест связывает функцию-потребителя
с `TypedDict` по аннотации параметра `payload` и сверяет фактически прочитанные
ключи с объявленными полями. Функция без типа обязана быть в явном списке
исключений с причиной — «payload неизвестного вида» не проходит молча.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from src.application.events import (
    PAYLOAD_TYPES,
    CitationPayload,
    EventKind,
    MessageFinalPayload,
    payload_type_for,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PROJECTION_ROOT = _REPO_ROOT / 'src/ui_reflex/projection'

#: Имена классов payload, объявленных в реестре каталога.
_PAYLOAD_TYPE_NAMES: frozenset[str] = frozenset(payload_type.__name__ for payload_type in PAYLOAD_TYPES.values())

#: Поля каждого `TypedDict`: верхний уровень payload, вложенность проверяется типами.
_PAYLOAD_FIELDS: dict[str, frozenset[str]] = {
    payload_type.__name__: frozenset(payload_type.__annotations__) for payload_type in PAYLOAD_TYPES.values()
}

#: Типы, которые означают «payload не сужен к одному kind».
_UNTYPED_MARKERS: frozenset[str] = frozenset({'Any', 'Mapping', 'MutableMapping', 'dict', 'object'})

#: Функции, где payload намеренно не типизирован. Ключ — путь от корня репозитория
#: и полное имя функции; значение — причина, почему схема здесь не применима.
_UNTYPED_PAYLOAD_EXCEPTIONS: dict[tuple[str, str], str] = {
    ('src/ui_reflex/projection/chat.py', 'ChatView.apply'): (
        'диспетчер всех kind: тип payload выбирается веткой по kind, а не сигнатурой'
    ),
    ('src/ui_reflex/projection/chat.py', 'terminal_notice'): (
        'публичная граница читает payload из JSONB журнала; схему применяет _terminal_notice'
    ),
}


def _annotation_names(node: ast.expr | None) -> set[str]:  # noqa: PLR0911 - линейный разбор форм AST-узла
    """Собрать имена из аннотации, включая объединение через `|`."""
    if node is None:
        return set()
    if isinstance(node, ast.Name):
        return {node.id}
    if isinstance(node, ast.Attribute):
        return {node.attr}
    if isinstance(node, ast.Subscript):
        return _annotation_names(node.value)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _annotation_names(node.left) | _annotation_names(node.right)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return set(node.value.replace(' ', '').split('|'))
    return set()


def _payload_parameter(node: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.arg | None:
    """Вернуть параметр `payload`, если он объявлен у функции."""
    arguments = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
    return next((argument for argument in arguments if argument.arg == 'payload'), None)


def _payload_keys(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[tuple[str, int]]:
    """Собрать обращения `payload.get('key')` и `payload['key']` верхнего уровня.

    Во вложенные функции и классы не спускаемся: у них свой payload и своя
    аннотация. `payload['error']['message']` даёт только `error`: вложенные
    ключи относятся к вложенному `TypedDict`, а не к конверту события.
    """
    found: list[tuple[str, int]] = []

    def walk(current: ast.AST) -> None:
        for child in ast.iter_child_nodes(current):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
                continue
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr == 'get'
                and isinstance(child.func.value, ast.Name)
                and child.func.value.id == 'payload'
                and child.args
                and isinstance(child.args[0], ast.Constant)
                and isinstance(child.args[0].value, str)
            ):
                found.append((child.args[0].value, child.lineno))
            if (
                isinstance(child, ast.Subscript)
                and isinstance(child.value, ast.Name)
                and child.value.id == 'payload'
                and isinstance(child.slice, ast.Constant)
                and isinstance(child.slice.value, str)
            ):
                found.append((child.slice.value, child.lineno))
            walk(child)

    walk(node)
    return found


class _ConsumerCollector(ast.NodeVisitor):
    """Собрать функции модуля с их полными именами (класс → метод)."""

    def __init__(self) -> None:
        self.functions: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]] = []
        self._scope: list[str] = []

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scope.append(node.name)
        self.generic_visit(node)
        self._scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self.functions.append(('.'.join([*self._scope, node.name]), node))
        self._scope.append(node.name)
        self.generic_visit(node)
        self._scope.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self.functions.append(('.'.join([*self._scope, node.name]), node))
        self._scope.append(node.name)
        self.generic_visit(node)
        self._scope.pop()


def _scan_source(relative_path: str, source: str) -> list[str]:
    """Проверить один модуль и вернуть нарушения контракта (пусто — всё сходится)."""
    problems: list[str] = []
    tree = ast.parse(source, filename=relative_path)
    collector = _ConsumerCollector()
    collector.visit(tree)
    for qualname, function in collector.functions:
        parameter = _payload_parameter(function)
        if parameter is None:
            continue
        keys = _payload_keys(function)
        if not keys:
            continue
        names = _annotation_names(parameter.annotation)
        typed = names & _PAYLOAD_TYPE_NAMES
        untyped = names & _UNTYPED_MARKERS
        if typed and untyped:
            problems.append(f'{relative_path}::{qualname}: payload смешивает TypedDict и {sorted(untyped)}')
            continue
        if not typed:
            if (relative_path, qualname) in _UNTYPED_PAYLOAD_EXCEPTIONS:
                continue
            problems.append(
                f'{relative_path}::{qualname}: payload без типа схемы '
                f'(аннотация {sorted(names) or "отсутствует"}); укажите TypedDict или исключение с причиной'
            )
            continue
        unknown_names = {
            name
            for name in names
            if name not in _PAYLOAD_TYPE_NAMES and name not in _UNTYPED_MARKERS and name != 'None'
        }
        if unknown_names:
            problems.append(f'{relative_path}::{qualname}: неизвестный тип payload {sorted(unknown_names)}')
            continue
        allowed = frozenset().union(*(_PAYLOAD_FIELDS[name] for name in typed))
        for key, lineno in keys:
            if key not in allowed:
                problems.append(
                    f'{relative_path}::{qualname}:{lineno}: ключ {key!r} не объявлен в '
                    f'payload {sorted(typed)} (доступно: {sorted(allowed)})'
                )
    return problems


def _projection_modules() -> list[Path]:
    """Все Python-модули проекции: поверхность чтения payload в UI."""
    return sorted(path for path in _PROJECTION_ROOT.glob('*.py'))


@pytest.mark.parametrize('module', _projection_modules(), ids=lambda path: path.name)
def test_projection_reads_only_declared_payload_fields(module: Path) -> None:
    """Каждый ключ, прочитанный проекцией, объявлен в схеме своего события."""
    relative = module.relative_to(_REPO_ROOT).as_posix()

    problems = _scan_source(relative, module.read_text(encoding='utf-8'))

    assert problems == []


def test_registry_covers_every_event_kind() -> None:
    """Реестр `kind → TypedDict` полон и не содержит лишних записей."""
    assert set(PAYLOAD_TYPES) == set(EventKind)
    for kind in EventKind:
        assert payload_type_for(kind) is PAYLOAD_TYPES[kind]
        assert payload_type_for(kind.value) is PAYLOAD_TYPES[kind]


def test_reserved_kinds_have_empty_payload_schema() -> None:
    """Зарезервированное событие не получает полей до реализации."""
    assert _PAYLOAD_FIELDS['ArtifactReferencePayload'] == frozenset()
    assert PAYLOAD_TYPES[EventKind.ARTIFACT_REFERENCE].__name__ == 'ArtifactReferencePayload'


def test_citation_payload_has_closed_contract_fields() -> None:
    """Citations — только kind/ref/status, прикреплённые к `message.final`."""
    assert set(CitationPayload.__annotations__) == {'kind', 'ref', 'status'}
    assert set(MessageFinalPayload.__annotations__) == {'text', 'citations'}
    assert PAYLOAD_TYPES[EventKind.MESSAGE_FINAL].__name__ == 'MessageFinalPayload'


def test_approval_resolved_payload_has_receipt_fields() -> None:
    """Реализованное `approval.resolved` объявляет идентификаторы, решения и агента."""
    assert _PAYLOAD_FIELDS['ApprovalResolvedPayload'] == frozenset({'proposal_ids', 'decisions', 'agent_id'})
    assert PAYLOAD_TYPES[EventKind.APPROVAL_RESOLVED].__name__ == 'ApprovalResolvedPayload'


def test_scanner_accepts_declared_key() -> None:
    """Объявленное поле своего вида не считается нарушением."""
    source = """
from src.application.events import RunTerminalPayload


def consume(payload: RunTerminalPayload) -> str:
    return str(payload.get('status') or '')
"""

    assert _scan_source('synthetic.py', source) == []


def test_scanner_rejects_fictional_key() -> None:
    """Вымышленный ключ — нарушение, даже если код синтаксически корректен."""
    source = """
from src.application.events import RunTerminalPayload


class View:
    def consume(self, payload: RunTerminalPayload) -> str:
        return str(payload.get('bogus_key') or '')
"""

    problems = _scan_source('synthetic.py', source)

    assert any('bogus_key' in problem for problem in problems), problems
    assert any('View.consume' in problem for problem in problems), problems


def test_scanner_rejects_untyped_payload_without_reason() -> None:
    """Payload без схемы и без явного исключения не проходит молча."""
    source = """
from collections.abc import Mapping
from typing import Any


def consume(payload: Mapping[str, Any]) -> str:
    return str(payload.get('status') or '')
"""

    problems = _scan_source('synthetic.py', source)

    assert any('без типа схемы' in problem for problem in problems), problems
