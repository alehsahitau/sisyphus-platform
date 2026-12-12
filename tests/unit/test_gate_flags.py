"""Тесты флагов обязательных контуров (`--require-db`, `--require-ui`).

Смысл флага — «skip не считается приёмкой»: без него прогон без PostgreSQL или
Chromium зелёный при нуле выполненных сценариев. Проверяется поведение хука на
вложенном прогоне pytest с тем же `tests/conftest.py`.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

pytest_plugins = ['pytester']

if TYPE_CHECKING:
    import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CONFTEST = (_REPO_ROOT / 'tests/conftest.py').read_text(encoding='utf-8')
#: Пропуск на этапе фикстуры, как у `stack` в E2E: отчёт приходит со `when='setup'`.
_SKIPPED = (
    'import pytest\n\n\n'
    '@pytest.fixture\n'
    'def stack():\n'
    '    pytest.skip("нет предусловий")\n\n\n'
    'def test_scenario(stack) -> None:\n'
    '    pass\n'
)


def _prepare(pytester: pytest.Pytester, directory: str) -> None:
    """Разложить конфигурацию репозитория и один заведомо пропускаемый тест."""
    pytester.makeconftest(_CONFTEST)
    target = pytester.mkdir(directory)
    target.joinpath('test_skip.py').write_text(_SKIPPED, encoding='utf-8')


def test_e2e_skip_stays_skip_without_flag(pytester: pytest.Pytester) -> None:
    """Локальный прогон без флага: пропуск с причиной — нормальный результат."""
    _prepare(pytester, 'e2e')

    result = pytester.runpytest('e2e', '-p', 'no:cacheprovider')

    result.assert_outcomes(skipped=1)


def test_require_ui_turns_e2e_skip_into_failure(pytester: pytest.Pytester) -> None:
    """С флагом браузерной приёмки пропуск сценария — провал контура."""
    _prepare(pytester, 'e2e')

    result = pytester.runpytest('e2e', '--require-ui', '-p', 'no:cacheprovider')

    assert result.ret != 0
    result.stdout.fnmatch_lines(['*UI acceptance required*'])


def test_require_db_does_not_fail_e2e_skip(pytester: pytest.Pytester) -> None:
    """Флаги контуров не пересекаются: DB-gate не судит браузерные сценарии."""
    _prepare(pytester, 'e2e')

    result = pytester.runpytest('e2e', '--require-db', '-p', 'no:cacheprovider')

    result.assert_outcomes(skipped=1)


def test_require_ui_does_not_fail_integration_skip(pytester: pytest.Pytester) -> None:
    """`--require-ui` не делает failure в `tests/integration`."""
    _prepare(pytester, 'integration')

    result = pytester.runpytest('integration', '--require-ui', '-p', 'no:cacheprovider')

    result.assert_outcomes(skipped=1)


def test_require_db_turns_integration_skip_into_failure(pytester: pytest.Pytester) -> None:
    """Прежний контракт сохранён: `--require-db` валит skip интеграции."""
    _prepare(pytester, 'integration')

    result = pytester.runpytest('integration', '--require-db', '-p', 'no:cacheprovider')

    assert result.ret != 0
    result.stdout.fnmatch_lines(['*DB integration required*'])
