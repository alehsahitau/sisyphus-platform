"""Тесты флагов обязательных контуров (`--require-db`, `--require-ui`).

Смысл флага — «skip не считается приёмкой»: без него прогон без PostgreSQL или
Chromium зелёный при нуле выполненных сценариев. Проверяется поведение хука на
вложенном прогоне pytest с тем же `tests/conftest.py`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest_plugins = ['pytester']

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CONFTEST = (_REPO_ROOT / 'tests/conftest.py').read_text(encoding='utf-8')
_REQUIRE_DB_ENV = 'SISYPHUS_REQUIRE_DB_INTEGRATION'
_REQUIRE_UI_ENV = 'SISYPHUS_REQUIRE_UI'
#: Пропуск на этапе фикстуры, как у `stack` в E2E: отчёт приходит со `when='setup'`.
_SKIPPED = (
    'import pytest\n\n\n'
    '@pytest.fixture\n'
    'def stack():\n'
    '    pytest.skip("нет предусловий")\n\n\n'
    'def test_scenario(stack) -> None:\n'
    '    pass\n'
)
_SKIPPED_BROWSER = (
    'import pytest\n\n\n'
    '@pytest.fixture\n'
    'def browser_ready():\n'
    '    pytest.skip("нет Chromium")\n\n\n'
    '@pytest.mark.browser\n'
    'def test_browser_scenario(browser_ready) -> None:\n'
    '    pass\n'
)


@pytest.fixture(autouse=True)
def _clear_gate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Изолировать проверки от переменных окружения стенда."""
    monkeypatch.delenv(_REQUIRE_DB_ENV, raising=False)
    monkeypatch.delenv(_REQUIRE_UI_ENV, raising=False)


def _prepare(pytester: pytest.Pytester, directory: str) -> None:
    """Разложить конфигурацию репозитория и один заведомо пропускаемый тест."""
    pytester.makeconftest(_CONFTEST)
    target = pytester.mkdir(directory)
    target.joinpath('test_skip.py').write_text(_SKIPPED, encoding='utf-8')


def _prepare_browser(pytester: pytest.Pytester) -> None:
    """Разложить конфигурацию и пропускаемый тест с маркером `browser`."""
    pytester.makeconftest(_CONFTEST)
    target = pytester.mkdir('other')
    target.joinpath('test_browser_skip.py').write_text(_SKIPPED_BROWSER, encoding='utf-8')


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
    assert 'SISYPHUS_E2E_DATABASE_URL' in result.stdout.str()
    assert 'SISYPHUS_E2E_ADMIN_URL' in result.stdout.str()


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


def test_require_db_env_turns_integration_skip_into_failure(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Env-переключатель `SISYPHUS_REQUIRE_DB_INTEGRATION=1` действует как флаг."""
    _prepare(pytester, 'integration')
    monkeypatch.setenv(_REQUIRE_DB_ENV, '1')

    result = pytester.runpytest('integration', '-p', 'no:cacheprovider')

    assert result.ret != 0
    result.stdout.fnmatch_lines(['*DB integration required*'])


def test_require_ui_env_turns_e2e_skip_into_failure(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Env-переключатель `SISYPHUS_REQUIRE_UI=1` валит skip браузерной приёмки."""
    _prepare(pytester, 'e2e')
    monkeypatch.setenv(_REQUIRE_UI_ENV, '1')

    result = pytester.runpytest('e2e', '-p', 'no:cacheprovider')

    assert result.ret != 0
    result.stdout.fnmatch_lines(['*UI acceptance required*'])


def test_browser_marker_skip_stays_skip_without_flag(pytester: pytest.Pytester) -> None:
    """`@pytest.mark.browser` следует тому же правилу skip, что и `tests/e2e`."""
    _prepare_browser(pytester)

    result = pytester.runpytest('other', '-p', 'no:cacheprovider')

    result.assert_outcomes(skipped=1)


def test_require_ui_turns_browser_marker_skip_into_failure(pytester: pytest.Pytester) -> None:
    """С `--require-ui` пропуск теста с маркером `browser` — провал контура."""
    _prepare_browser(pytester)

    result = pytester.runpytest('other', '--require-ui', '-p', 'no:cacheprovider')

    assert result.ret != 0
    result.stdout.fnmatch_lines(['*UI acceptance required*'])


def test_require_db_does_not_fail_browser_marker_skip(pytester: pytest.Pytester) -> None:
    """Флаги контуров не пересекаются: DB-gate не судит `browser`-тесты."""
    _prepare_browser(pytester)

    result = pytester.runpytest('other', '--require-db', '-p', 'no:cacheprovider')

    result.assert_outcomes(skipped=1)
