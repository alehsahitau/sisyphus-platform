"""Проверки карты структуры (`scripts/quality/project_structure.py`).

Синтетические пакеты во временном каталоге доказывают, что граф строится по
AST, пакетные `__init__` не становятся узлами, нарушения матрицы и SCC
классифицируются, строковые ссылки не выглядят мёртвым кодом, а вывод
детерминирован и сериализуем.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import scripts.quality.project_structure as structure

from tests.contract.test_clean_architecture_contracts import _LAYER_MATRIX

if TYPE_CHECKING:
    from pathlib import Path


def _write(root: Path, relative: str, source: str) -> None:
    """Создаёт файл вместе с родительскими каталогами."""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding='utf-8')


def _make_graph(base: Path) -> None:
    """Пакет, где фасад `domain/__init__` реэкспортирует класс из подмодуля."""
    _write(base, 'src/__init__.py', '')
    _write(base, 'src/domain/__init__.py', 'from src.domain.user import User\n')
    _write(base, 'src/domain/user.py', 'class User:\n    pass\n')
    _write(base, 'src/application/__init__.py', '')
    _write(
        base,
        'src/application/service.py',
        'from src.domain import User\n\n\nclass Service:\n    def run(self, user: User) -> User:\n        return user\n',
    )
    _write(base, 'src/bootstrap/__init__.py', '')
    _write(base, 'src/bootstrap/entrypoints/__init__.py', '')
    _write(
        base,
        'src/bootstrap/entrypoints/main.py',
        'from src.application.service import Service\n',
    )


def _pairs(report: structure.Report) -> set[tuple[str, str]]:
    """Множество пар рёбер без классификации."""
    return {(edge.source, edge.target) for edge in report.edges}


def test_layer_matrix_matches_clean_architecture_contract() -> None:
    """Матрица карты совпадает с контрактной, чтобы разрешения не разъезжались."""
    assert structure.LAYER_MATRIX == _LAYER_MATRIX


def test_import_graph_resolves_symbols_and_reexports(tmp_path: Path) -> None:
    """Импорт символа из фасада ведёт к модулю-определению, а не к пакету."""
    # Arrange
    _make_graph(tmp_path)

    # Act
    report = structure.build_report(tmp_path / 'src', entrypoints=('src/bootstrap/entrypoints',))

    # Assert
    assert ('src.application.service', 'src.domain.user') in _pairs(report)
    assert ('src.application.service', 'src.domain') not in _pairs(report)
    assert ('src.domain', 'src.domain.user') not in _pairs(report)
    assert report.cycles == ()


def test_package_init_is_not_a_graph_node(tmp_path: Path) -> None:
    """`__init__.py` остаётся пакетом, но не отдельным узлом и не ребром графа."""
    # Arrange
    root = tmp_path / 'src'
    _write(root, '__init__.py', '')
    _write(root, 'pkg/__init__.py', 'from src.pkg.a import A\nfrom src.pkg.hidden import Hidden\n')
    _write(root, 'pkg/a.py', 'class A:\n    pass\n')
    _write(root, 'pkg/hidden.py', 'class Hidden:\n    pass\n')
    _write(root, 'pkg/b.py', 'from src.pkg import A\n\n\nclass B:\n    pass\n')

    # Act
    report = structure.build_report(root, entrypoints=('src/pkg/b.py',))

    # Assert
    assert 'src.pkg' not in {module.name for module in report.modules}
    assert not any('src.pkg' in pair for pair in _pairs(report))
    assert 'src.pkg' in {package.name for package in report.packages}
    assert 'src.pkg.hidden' not in {orphan.module for orphan in report.orphans}
    assert report.cycles == ()


def test_reexport_does_not_create_false_cycle(tmp_path: Path) -> None:
    """Фасад импортирует подмодуль, подмодуль берёт символ из фасада — цикла нет."""
    # Arrange
    root = tmp_path / 'src'
    _write(root, '__init__.py', '')
    _write(root, 'pkg/__init__.py', 'from src.pkg.a import A\nfrom src.pkg.b import B\n')
    _write(root, 'pkg/a.py', 'from src.pkg import B\n\n\nclass A:\n    pass\n')
    _write(root, 'pkg/b.py', 'class B:\n    pass\n')

    # Act
    report = structure.build_report(root, entrypoints=('src/pkg',))

    # Assert
    assert ('src.pkg.a', 'src.pkg.b') in _pairs(report)
    assert report.cycles == ()


def test_module_metrics_count_incoming_and_outgoing(tmp_path: Path) -> None:
    """Ca/Ce считаются по рёбрам, импорт из entrypoint делает модуль используемым."""
    # Arrange
    _make_graph(tmp_path)

    # Act
    report = structure.build_report(tmp_path / 'src', entrypoints=('src/bootstrap/entrypoints',))
    service = next(item for item in report.modules if item.name == 'src.application.service')

    # Assert
    assert service.ce == 1
    assert service.ca == 1
    assert service.instability == 0.5


def test_abstractness_sees_abc_protocol_and_interface(tmp_path: Path) -> None:
    """A считает ABC, Protocol и класс, где каждый публичный метод не реализован."""
    # Arrange
    root = tmp_path / 'src'
    _write(root, '__init__.py', '')
    _write(
        root,
        'ports.py',
        'from abc import ABC, abstractmethod\n'
        'from typing import Protocol\n\n'
        'class Port(ABC):\n'
        '    @abstractmethod\n'
        '    def run(self) -> None: ...\n\n'
        'class Reader(Protocol):\n'
        '    def read(self) -> str: ...\n\n'
        'class Impl:\n'
        '    def run(self) -> None:\n'
        '        pass\n',
    )

    # Act
    report = structure.build_report(root, entrypoints=('src/ports.py',))

    # Assert
    module = next(item for item in report.modules if item.name == 'src.ports')
    assert module.classes == 3
    assert module.abstract_classes == 2
    assert module.abstractness == 0.667


def test_module_level_cycle_is_import_time(tmp_path: Path) -> None:
    """Два модульных импорта друг друга дают import-time цикл."""
    # Arrange
    root = tmp_path / 'src'
    _write(root, '__init__.py', '')
    _write(root, 'pkg/__init__.py', '')
    _write(root, 'pkg/a.py', 'from src.pkg.b import B\n\n\nclass A:\n    pass\n')
    _write(root, 'pkg/b.py', 'from src.pkg.a import A\n\n\nclass B:\n    pass\n')

    # Act
    report = structure.build_report(root, entrypoints=('src/pkg/a.py',))

    # Assert
    assert len(report.cycles) == 1
    assert report.cycles[0].members == ('src.pkg.a', 'src.pkg.b')
    assert report.cycles[0].verdict == structure.IMPORT_TIME
    assert report.cycles[0].break_points == ()


def test_lazy_cycle_is_broken_with_break_point(tmp_path: Path) -> None:
    """Обратное ребро внутри функции — разрыв, а не import-time цикл."""
    # Arrange
    root = tmp_path / 'src'
    _write(root, '__init__.py', '')
    _write(root, 'pkg/__init__.py', '')
    _write(root, 'pkg/a.py', 'from src.pkg.b import B\n\n\nclass A:\n    pass\n')
    _write(
        root,
        'pkg/b.py',
        'def make() -> None:\n    from src.pkg.a import A\n\n    _ = A\n',
    )

    # Act
    report = structure.build_report(root, entrypoints=('src/pkg/a.py',))

    # Assert
    assert len(report.cycles) == 1
    assert report.cycles[0].verdict == structure.BROKEN
    assert [(edge.source, edge.target, edge.kind) for edge in report.cycles[0].break_points] == [
        ('src.pkg.b', 'src.pkg.a', structure.EDGE_FUNC),
    ]


def test_type_checking_cycle_is_broken_and_classified(tmp_path: Path) -> None:
    """Обратное ребро под `TYPE_CHECKING` помечается как `tc` и разрывает цикл."""
    # Arrange
    root = tmp_path / 'src'
    _write(root, '__init__.py', '')
    _write(root, 'pkg/__init__.py', '')
    _write(root, 'pkg/a.py', 'from src.pkg.b import B\n\n\nclass A:\n    pass\n')
    _write(
        root,
        'pkg/b.py',
        'from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from src.pkg.a import A\n\n\nclass B:\n    pass\n',
    )

    # Act
    report = structure.build_report(root, entrypoints=('src/pkg/a.py',))

    # Assert
    assert report.cycles[0].verdict == structure.BROKEN
    assert [(edge.source, edge.target, edge.kind) for edge in report.cycles[0].break_points] == [
        ('src.pkg.b', 'src.pkg.a', structure.EDGE_TC),
    ]


def test_layer_violation_is_reported(tmp_path: Path) -> None:
    """domain не может импортировать infrastructure."""
    # Arrange
    root = tmp_path / 'src'
    _write(root, '__init__.py', '')
    _write(root, 'domain/__init__.py', '')
    _write(root, 'domain/bad.py', 'from src.infrastructure.db import Db\n')
    _write(root, 'infrastructure/__init__.py', '')
    _write(root, 'infrastructure/db.py', 'class Db:\n    pass\n')

    # Act
    report = structure.build_report(root, entrypoints=('src/domain/bad.py',))

    # Assert
    assert len(report.violations) == 1
    assert report.violations[0].source_layer == 'domain'
    assert report.violations[0].target_layer == 'infrastructure'
    assert report.violations[0].count == 1


def test_string_and_dynamic_references_keep_module_reachable(tmp_path: Path) -> None:
    """`module:attr`, `import_module('const')` и `getattr` не выглядят мёртвым кодом."""
    # Arrange
    root = tmp_path / 'src'
    _write(root, '__init__.py', '')
    _write(root, 'run.py', "LOOP_FACTORY = 'src.runtime.loop:make_loop'\n")
    _write(root, 'runtime/__init__.py', '')
    _write(root, 'runtime/loop.py', 'def make_loop() -> None:\n    pass\n')
    _write(
        root,
        'loader.py',
        'import importlib\n\n\ndef load(name: str) -> object:\n'
        '    return importlib.import_module(name)\n\n\n'
        "getattr(object(), 'capability')\n",
    )
    _write(
        root,
        'constant_loader.py',
        "import importlib\n\nimportlib.import_module('src.runtime.loop')\n",
    )

    # Act
    report = structure.build_report(root, entrypoints=('src/run.py',))
    dynamic = {(edge.source, edge.kind, edge.target) for edge in report.dynamic_edges}

    # Assert
    assert ('src.run', 'string', 'src.runtime.loop') in dynamic
    assert ('src.loader', 'import', None) in dynamic
    assert ('src.loader', 'getattr', None) in dynamic
    assert ('src.constant_loader', 'import', 'src.runtime.loop') in dynamic
    assert ('src.constant_loader', 'src.runtime.loop', structure.EDGE_FUNC) in {
        (edge.source, edge.target, edge.kind) for edge in report.edges
    }
    assert 'src.runtime.loop' not in {orphan.module for orphan in report.orphans}


def test_unreachable_module_is_flagged_with_dynamic_hint(tmp_path: Path) -> None:
    """Неразрешённый `import_module(<var>)` помечает модуль как возможный динамический."""
    # Arrange
    root = tmp_path / 'src'
    _write(root, '__init__.py', '')
    _write(root, 'main/__init__.py', '')
    _write(root, 'main/app.py', '')
    _write(root, 'orphan/__init__.py', '')
    _write(root, 'orphan/module.py', '')
    _write(root, 'dyn/__init__.py', '')
    _write(
        root,
        'dyn/loader.py',
        'import importlib\n\n\ndef load(name: str) -> object:\n    return importlib.import_module(name)\n',
    )

    # Act
    report = structure.build_report(root, entrypoints=('src/main/app.py',))
    hints = {orphan.module: orphan.dynamic_hint for orphan in report.orphans}

    # Assert
    assert hints['src.orphan.module'] is False
    assert hints['src.dyn.loader'] is True


def test_repository_src_has_no_import_time_cycles() -> None:
    """Реальное дерево `src` не содержит циклов уровня модуля (lazy/tc допустимы)."""
    report = structure.build_report(
        structure.REPO_ROOT / 'src',
        entrypoints=structure.DEFAULT_ENTRYPOINTS,
    )

    import_time = [cycle.members for cycle in report.cycles if cycle.verdict == structure.IMPORT_TIME]
    assert not import_time, f'Import-time циклы в src: {import_time}'


def test_output_is_deterministic_and_json_serializable(tmp_path: Path) -> None:
    """Повторный расчёт даёт тот же markdown, а JSON разбирается стандартной библиотекой."""
    # Arrange
    _make_graph(tmp_path)
    root = tmp_path / 'src'

    # Act
    first = structure.build_report(root, entrypoints=('src/bootstrap/entrypoints',))
    second = structure.build_report(root, entrypoints=('src/bootstrap/entrypoints',))
    payload = json.loads(structure.render_json(first))

    # Assert
    assert structure.render_markdown(first) == structure.render_markdown(second)
    assert structure.render_json(first) == structure.render_json(second)
    assert first.edges == tuple(sorted(first.edges, key=lambda edge: (edge.source, edge.target)))
    assert payload['summary']['graph_nodes'] == len(first.modules)
    assert isinstance(json.dumps(first.as_dict()), str)
