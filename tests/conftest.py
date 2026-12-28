"""Общие настройки pytest для обязательных DB- и UI-контуров.

Без флагов интеграционные и браузерные тесты штатно пропускаются на машине без
PostgreSQL/Chromium: причина пишется в отчёте. В release/CI контуре
`--require-db`/`--require-ui` (или переменные окружения) превращает такой skip
в ошибку: «зелёный» прогон без выполненных сценариев запрещён.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator

_REQUIRE_DB_ENV = 'SISYPHUS_REQUIRE_DB_INTEGRATION'
_REQUIRE_UI_ENV = 'SISYPHUS_REQUIRE_UI'
_INTEGRATION = 'integration'
_E2E = 'e2e'
_BROWSER = 'browser'

_BROWSER_SKIP_MESSAGE = (
    'UI acceptance required: {nodeid} пропущен. Установите Chromium и повторите; '
    'skip браузерного теста запрещён для release-gate.'
)


def pytest_addoption(parser: Any) -> None:
    """Добавить явные флаги обязательных контуров."""
    parser.addoption(
        '--require-db',
        action='store_true',
        default=False,
        help='Считать skip в tests/integration ошибкой (release/CI gate).',
    )
    parser.addoption(
        '--require-ui',
        action='store_true',
        default=False,
        help='Считать skip в tests/e2e ошибкой (браузерная приёмка).',
    )


def _enabled(config: Any, option: str, env: str) -> bool:
    """Включён ли обязательный контур: флаг командной строки или env-переключатель."""
    return bool(config.getoption(option)) or os.getenv(env) == '1'


def _require_db(config: Any) -> bool:
    """Включён ли обязательный DB-контур."""
    return _enabled(config, '--require-db', _REQUIRE_DB_ENV)


def _require_ui(config: Any) -> bool:
    """Включён ли обязательный браузерный контур."""
    return _enabled(config, '--require-ui', _REQUIRE_UI_ENV)


#: Каталог контура, его переключатель и текст отказа: одно правило на контур.
_GATES: tuple[tuple[str, Any, str], ...] = (
    (
        _INTEGRATION,
        _require_db,
        (
            'DB integration required: {nodeid} пропущен. '
            'Поднимите PostgreSQL и повторите; skip без БД запрещён для release-gate.'
        ),
    ),
    (
        _E2E,
        _require_ui,
        (
            'UI acceptance required: {nodeid} пропущен. '
            'Задайте изолированную E2E-БД (SISYPHUS_E2E_DATABASE_URL или SISYPHUS_E2E_ADMIN_URL '
            'через `make.exe test-ui`/`scripts.dev.e2e_runner`), установите Chromium, '
            'освободите порт 8913 и повторите; fallback на dev-БД запрещён, '
            'skip браузерной приёмки запрещён для release-gate.'
        ),
    ),
)


@pytest.fixture(scope='session', autouse=True)
def _installed_i18n_catalog() -> None:
    """Установить каталог подписей один раз, как точка входа в процессе."""
    from src.infrastructure.config.i18n_files import install_catalog_files  # noqa: PLC0415 - импорт только на время прогона

    install_catalog_files()


@pytest.fixture(autouse=True)
def _isolated_config_cache() -> Iterator[None]:
    """Сбросить кэш `BaseAppConfig` до и после каждого теста.

    Кэш глобальный (`_INSTANCES`), поэтому тест, меняющий env, отдавал бы
    следующему тесту конфиг предыдущего профиля — это давало ложные зелёные и
    ложные красные результаты. Ручные `clear_config_cache()` внутри сценариев
    остаются: они перечитывают конфиг посреди теста.
    """
    from src.infrastructure.config.app_config import clear_config_cache  # noqa: PLC0415 - импорт только на время теста

    clear_config_cache()
    yield
    clear_config_cache()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: Any, call: Any) -> Any:
    """Превратить skip обязательного контура в failure.

    Skip остаётся доступным локально: без предусловий тест честно сообщает
    причину. В release-контуре та же причина — это недоказанная приёмка, поэтому
    отчёт получает `failed` с текстом, где искать предусловие.
    """
    outcome = yield
    report = outcome.get_result()
    if not report.skipped:
        return
    parts = item.path.parts
    for directory, enabled, message in _GATES:
        if directory in parts and enabled(item.config):
            report.outcome = 'failed'
            report.longrepr = message.format(nodeid=item.nodeid)
            return
    # Chromium-тесты живут рядом со своими адаптерами, а не в tests/e2e:
    # маркер `browser` делает для них то же правило, что путь для e2e.
    if item.get_closest_marker(_BROWSER) is not None and _require_ui(item.config):
        report.outcome = 'failed'
        report.longrepr = _BROWSER_SKIP_MESSAGE.format(nodeid=item.nodeid)
