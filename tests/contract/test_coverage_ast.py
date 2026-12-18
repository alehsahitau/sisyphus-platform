"""AST-контракты покрытия: PG-адаптер покрыт только при вызове конструктора.

Текстовая проверка засчитывала упоминание имени класса в docstring, комментарии
или неиспользуемом импорте integration-теста. Здесь адаптер считается
покрытым, только если в AST интеграционного теста есть вызов его конструктора
(включая импорт под алиасом и доступ через модуль).
"""

from __future__ import annotations

from pathlib import Path

from tests.support.coverage_ast import missing_integration_adapters, read_sources

_ROOT = Path(__file__).resolve().parents[2]
_PERSISTENCE_ROOT = _ROOT / 'src' / 'infrastructure' / 'persistence'
_INTEGRATION_ROOT = _ROOT / 'tests' / 'integration'


def test_textual_adapter_mention_does_not_prove_coverage() -> None:
    """Docstring, комментарий, импорт и ссылка без вызова не считаются покрытием."""
    integration = '''
"""PostgresDemoAdapter покрыт в другом месте."""
# PostgresDemoAdapter(pool=pool)
from src.infrastructure.persistence import PostgresDemoAdapter


def test_probe() -> None:
    adapter_cls = PostgresDemoAdapter
    return None
'''

    missing = missing_integration_adapters(
        ['class PostgresDemoAdapter:\n    pass\n'],
        [integration],
    )

    assert missing == ['PostgresDemoAdapter']


def test_constructor_call_with_import_alias_proves_coverage() -> None:
    """Вызов конструктора через импорт-алиас и через модуль закрывает покрытие."""
    alias_source = """
from src.infrastructure.persistence import PostgresDemoAdapter as Adapter


def test_probe(pool) -> None:
    Adapter(pool=pool)
"""
    module_source = """
import src.infrastructure.persistence as persistence


def test_probe(pool) -> None:
    persistence.PostgresDemoAdapter(pool=pool)
"""

    assert missing_integration_adapters(['class PostgresDemoAdapter:\n    pass\n'], [alias_source]) == []
    assert missing_integration_adapters(['class PostgresDemoAdapter:\n    pass\n'], [module_source]) == []


def test_every_postgres_adapter_is_constructed_in_integration_tests() -> None:
    """Каждый конкретный PG-адаптер конструируется в `tests/integration`.

    Исключений нет: одна реализация хранилища — порт, PG-адаптер, каталог и
    интеграционный тест. `_PoolBound` — базовый класс без префикса `Postgres`,
    поэтому в проверку не попадает.
    """
    adapter_files = sorted(path for path in _PERSISTENCE_ROOT.rglob('*.py') if '__pycache__' not in path.parts)
    integration_files = sorted(path for path in _INTEGRATION_ROOT.glob('*.py') if '__pycache__' not in path.parts)

    missing = missing_integration_adapters(
        read_sources(adapter_files),
        read_sources(integration_files),
    )

    assert missing == [], f'PG-адаптеры без конструктора в integration-тестах: {missing}'
