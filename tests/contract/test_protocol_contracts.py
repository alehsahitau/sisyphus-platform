"""Контракт `Protocol`-абстракций: классификация всех протоколов и AST-потребители.

Старый текстовый поиск имени по исходнику считал упоминание в комментарии или
docstring потребителем, а `Port` вне `ports.py` не попадал в проверку. Здесь
обнаруживаются все `Protocol`-классы `src` и потребитель ищется только по
AST-импортам и аннотациям вне модуля объявления.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

#: Протоколы, которые намеренно не являются портами-контрактами хранилищ/сервисов.
#: Новый `Protocol` обязан попасть либо сюда с причиной, либо получить суффикс `Port`.
_NON_PORT_PROTOCOLS: dict[str, str] = {
    # UI view-протоколы: структурное чтение состояния без отдельного порта слоя.
    'AgentCatalogView': 'UI view состояния каталога агентов',
    'ApprovalsStateView': 'UI view состояния HITL-очереди',
    'AutomationsStateView': 'UI view списка автоматизаций и формы настройки триггера',
    'CliTokensView': 'UI view списка CLI-токенов',
    'DocsView': 'UI view раздела справки',
    'FeedbackView': 'UI view оценки ответа',
    'FollowPort': 'внутренний view-протокол цикла сопровождения запуска',
    'HistoryStateView': 'UI view истории разговоров',
    'HitlChatView': 'UI view карточек HITL в чате',
    'LifecycleStateView': 'UI view действий жизненного цикла',
    'McpStateView': 'UI view состояния MCP-раздела',
    'McpView': 'UI view строки MCP-сервера',
    'MemoryStateView': 'UI view раздела памяти',
    'ModelSelectionView': 'UI view выбора модели',
    'OutboxState': 'UI view очереди сообщений активного запуска',
    'ResearchStateView': 'UI view раздела исследований',
    'SettingsView': 'UI view настроек',
    'WatchPort': 'внутренний view-протокол наблюдения за разговором',
    # Структурные view/callback-контракты вне портов жизненного цикла.
    'AgentSpecView': 'структурное view-представление спецификации агента',
    '_CitationAccumulator': 'внутренний helper-контракт накопителя проекции для проверки citations',
    'DecisionModelGuard': 'локальный структурный контракт guard decision models для middleware',
    'ReasoningCapabilityLike': 'структурное view capability для проверки уровня reasoning в application',
    'ScreeningPolicyRuntime': 'локальный структурный контракт screening-рантайма',
    'ScreeningTelemetry': 'локальный структурный контракт телеметрии screening',
    'SubagentSpanHandle': 'локальная ручка активного спана телеметрии, не порт слоя',
    'KekProvider': 'инфраструктурный интерфейс KEK/KMS Secret Vault, не порт слоя application',
    'TaskHandler': 'контракт обработчика task-core без суффикса Port',
    'TaskOutcomeSink': 'контракт приёмника исхода task-core без суффикса Port',
    'TraceContextFactory': 'callback-фабрика контекста трассировки',
    'TracingBackend': 'нейтральный SPI backend-адаптера трейсинга (не порт слоя)',
    'ObservabilityBackend': 'SPI backend-адаптеров наблюдаемости (не порт слоя)',
    'UsageLedgerRecorder': 'callback-приёмник usage вложенных графов в run-scoped ledger',
    'DockerRunner': 'внутренний callback-исполнитель Docker CLI для DI и тестов',
    'WorkspaceProvider': 'контракт провайдера sandbox-workspace вне портов слоёв',
    '_ExecBackend': 'внутренний helper sandbox-runner-а для data/doc-tools и тестов',
    # TYPE_CHECKING/тестовые хелперы сужают типы на месте объявления.
    '_Fetcher': 'внутренний helper HTTP-рендера (тестовый шов)',
    '_IdentityUserRepository': 'композитный TYPE_CHECKING-тип сборки auth-репозитория',
    '_TokenResolver': 'локальный резолвер Bearer-барьера',
}

#: Порты без отдельного AST-потребителя вне модуля объявления.
_PORT_CONSUMER_EXCEPTIONS: dict[str, str] = {
    'AuthPort': 'базовый агрегат `SessionAuthPort`; наследник объявлен в том же модуле',
    'GoalRunStarterPort': 'контракт `GoalProgressService.starter` из того же модуля, передаётся структурно',
    'DeclarativeMemoryStorePort': 'legacy-порт очистки Store: адаптер типизирован конкретным классом в container',
    'SessionAuthPort': 'базовый агрегат `AuthPort`; отдельных вызывающих вне модуля нет',
    'ToolScreeningPort': 'порт middleware ядра: поле `ScreeningBinding.port` в том же модуле',
    'TurnAcceptRunsPort': 'узкий вид `tx.runs` из поля `TurnAcceptContext` того же модуля',
    'WorkspaceCleanupPort': 'контракт `DeleteAccountUseCase.workspaces` из того же модуля',
}


@dataclass(frozen=True, slots=True)
class _ProtocolDeclaration:
    path: Path
    name: str
    capabilities: frozenset[str]


def _protocol_declarations_from_sources(sources: dict[Path, str]) -> dict[str, _ProtocolDeclaration]:
    """Найти все `Protocol`-классы в переданных исходниках и их публичные методы."""
    declarations: dict[str, _ProtocolDeclaration] = {}
    for path, source in sources.items():
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            if not any(ast.unparse(base).split('.')[-1] == 'Protocol' for base in node.bases):
                continue
            capabilities = frozenset(
                member.name
                for member in node.body
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and not member.name.startswith('_')
            )
            declarations[node.name] = _ProtocolDeclaration(
                path=path,
                name=node.name,
                capabilities=capabilities,
            )
    return declarations


def _source_files() -> dict[Path, str]:
    return {
        py_file: py_file.read_text(encoding='utf-8')
        for py_file in Path('src').rglob('*.py')
        if '__pycache__' not in py_file.parts
    }


def _protocol_declarations() -> dict[str, _ProtocolDeclaration]:
    return _protocol_declarations_from_sources(_source_files())


def _unclassified_protocols(declarations: dict[str, _ProtocolDeclaration]) -> list[str]:
    return sorted(name for name in declarations if name not in _NON_PORT_PROTOCOLS and not name.endswith('Port'))


def _declared_ports(
    declarations: dict[str, _ProtocolDeclaration] | None = None,
) -> dict[str, _ProtocolDeclaration]:
    items = declarations if declarations is not None else _protocol_declarations()
    return {
        name: declaration
        for name, declaration in items.items()
        if name.endswith('Port') and name not in _NON_PORT_PROTOCOLS
    }


def _expression_mentions(expression: ast.AST | None, name: str) -> bool:
    if expression is None:
        return False
    for node in ast.walk(expression):
        if isinstance(node, ast.Name) and node.id == name:
            return True
        if isinstance(node, ast.Attribute) and node.attr == name:
            return True
        if isinstance(node, ast.Constant) and node.value == name:
            return True
    return False


def _function_annotations(node: ast.FunctionDef | ast.AsyncFunctionDef) -> list[ast.expr]:
    arguments = [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
    if node.args.vararg is not None:
        arguments.append(node.args.vararg)
    if node.args.kwarg is not None:
        arguments.append(node.args.kwarg)
    expressions = [argument.annotation for argument in arguments if argument.annotation is not None]
    if node.returns is not None:
        expressions.append(node.returns)
    return expressions


def _annotation_expressions(tree: ast.AST) -> list[ast.expr]:
    expressions: list[ast.expr] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            expressions.extend(_function_annotations(node))
        elif isinstance(node, ast.AnnAssign) and node.annotation is not None:
            expressions.append(node.annotation)
        elif isinstance(node, ast.ClassDef):
            expressions.extend(node.bases)
        elif isinstance(node, ast.TypeAlias):
            expressions.append(node.value)
    return expressions


def _imports_protocol_name(tree: ast.AST, name: str) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and any((alias.asname or alias.name) == name for alias in node.names):
            return True
        if isinstance(node, ast.Import) and any(
            (alias.asname or alias.name).split('.')[-1] == name for alias in node.names
        ):
            return True
    return False


@lru_cache(maxsize=1024)
def _protocol_reference_names(source: str) -> frozenset[str]:
    """Собрать имена, на которые ссылается модуль импортом или аннотацией.

    Разбор исходника один раз на файл: поиск потребителя иначе повторно
    парсит AST каждого модуля для каждого порта и на большом `src` выходит за
    предел времени теста.
    """
    tree = ast.parse(source)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names.update(alias.asname or alias.name for alias in node.names if alias.name != '*')
        elif isinstance(node, ast.Import):
            names.update((alias.asname or alias.name).split('.')[-1] for alias in node.names)
    for expression in _annotation_expressions(tree):
        for node in ast.walk(expression):
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                names.add(node.value)
    return frozenset(names)


def _ast_uses_protocol(source: str, name: str) -> bool:
    return name in _protocol_reference_names(source)


def _port_consumers(
    port: _ProtocolDeclaration,
    sources: dict[Path, str],
) -> list[Path]:
    consumers: list[Path] = []
    for path, source in sources.items():
        if path == port.path or path.name == '__init__.py':
            continue
        if _ast_uses_protocol(source, port.name):
            consumers.append(path)
    return consumers


def test_protocol_discovery_sees_protocols_outside_ports_modules() -> None:
    """Обход AST находит `Protocol` в любом модуле, а не только в `ports.py`."""
    sources = {
        Path('src/application/demo/service.py'): """
from typing import Protocol

class DemoPort(Protocol):
    def read(self) -> str:
        ...

class DemoView(Protocol):
    value: str
""",
    }

    found = _protocol_declarations_from_sources(sources)

    assert sorted(found) == ['DemoPort', 'DemoView']
    assert found['DemoPort'].capabilities == frozenset({'read'})


def test_unclassified_protocol_must_be_named_port_or_allowlisted() -> None:
    """Новый `Protocol` без суффикса `Port` и без allowlist-причины падает."""
    declarations = {
        'DemoPort': _ProtocolDeclaration(Path('src/application/demo/ports.py'), 'DemoPort', frozenset()),
        'DemoView': _ProtocolDeclaration(Path('src/ui/view.py'), 'DemoView', frozenset()),
    }

    assert _unclassified_protocols(declarations) == ['DemoView']


def test_consumer_check_ignores_comments_docstrings_and_init_reexports() -> None:
    """Упоминание в тексте/`__init__.py` — не потребитель; AST-импорт и аннотация — да."""
    declaration = _ProtocolDeclaration(Path('src/application/demo/ports.py'), 'DemoPort', frozenset({'read'}))
    declared_source = """
from typing import Protocol

class DemoPort(Protocol):
    def read(self) -> str:
        ...
"""
    comment_only = """
# DemoPort используется только в комментарии и docstring.
def _unused() -> None:
    \"\"\"DemoPort\"\"\"
    return None
"""
    package_init = 'from src.application.demo.ports import DemoPort\n__all__ = ["DemoPort"]\n'
    import_consumer = 'from src.application.demo.ports import DemoPort\n'
    annotation_consumer = """
from __future__ import annotations

def load(port: DemoPort) -> None:
    return None
"""
    sources = {
        Path('src/application/demo/ports.py'): declared_source,
        Path('src/application/demo/comment.py'): comment_only,
        Path('src/application/demo/__init__.py'): package_init,
    }

    assert _port_consumers(declaration, sources) == []

    sources[Path('src/application/demo/importer.py')] = import_consumer
    assert _port_consumers(declaration, sources) == [Path('src/application/demo/importer.py')]

    sources.pop(Path('src/application/demo/importer.py'))
    sources[Path('src/application/demo/annotated.py')] = annotation_consumer
    assert _port_consumers(declaration, sources) == [Path('src/application/demo/annotated.py')]


def test_every_protocol_in_src_is_classified() -> None:
    """Каждый `Protocol` в `src` — либо `*Port`, либо явно описанный не-порт."""
    declarations = _protocol_declarations()

    assert not _unclassified_protocols(declarations), sorted(_unclassified_protocols(declarations))
    assert all(reason.strip() for reason in _NON_PORT_PROTOCOLS.values())


def test_every_declared_port_has_ast_consumer() -> None:
    """Порт без AST-потребителя вне модуля объявления — мёртвая абстракция."""
    sources = _source_files()
    offenders: list[str] = []
    for name, declaration in sorted(_declared_ports(_protocol_declarations_from_sources(sources)).items()):
        if name in _PORT_CONSUMER_EXCEPTIONS:
            continue
        if not _port_consumers(declaration, sources):
            offenders.append(f'{name} ({declaration.path.as_posix()})')

    assert not offenders, f'Порт без AST-потребителя: {sorted(offenders)}'
