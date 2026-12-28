"""Общие фикстуры E2E: один стек Reflex + fake worker на сессию.

Сервер и worker не зависят от данных конкретного сценария, поэтому стек
поднимается один раз на прогон (порт 8913), а изоляция обеспечивается очисткой
строк E2E-пользователя перед каждым тестом. Целевая БД задаётся только
`SISYPHUS_E2E_DATABASE_URL` (или создаётся runner'ом по
`SISYPHUS_E2E_ADMIN_URL`); fallback на dev/dotenv запрещён. Параллельный прогон
на том же порту и БД предотвращается session-lock `.ui_tests/e2e.lock`: чужой
живой lock не удаляется, а второй запуск получает понятный отказ. Логи стека и
артефакты падений лежат в `.ui_tests/`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Iterator


@pytest.fixture(scope='session')
def stack() -> Iterator[subprocess.Popen[str]]:
    """Поднять Reflex-сервер и fake worker один раз на сессию; убрать за собой.

    UI запускается в prebuilt-режиме: helper перед стартом сверяет manifest
    свежести и собирает фронтенд только при отсутствии/устаревании сборки.
    Остановка затрагивает только своё дерево процессов; занятый чужим
    слушателем порт — пропуск с причиной, а не kill чужого PID.
    """
    from tests.e2e import (  # noqa: PLC0415 - фикстура импортирует harness и модуль сценариев после сбора
        _harness,
        test_reflex_worker_acceptance as e2e,
    )

    try:
        target = _harness.e2e_database_url()
    except _harness.e2e_db.E2EDatabaseConfigError as exc:
        pytest.fail(str(exc), pytrace=False)
    if not target:
        pytest.skip(_harness.e2e_db.skip_hint_message())
    try:
        _harness.e2e_db.ensure_target_not_dev(target)
    except _harness.e2e_db.E2EDatabaseConfigError as exc:
        pytest.fail(str(exc), pytrace=False)

    db_name = _harness.database_name(target)
    try:
        lock = _harness.acquire_session_lock(port=_harness.DEFAULT_PORT, db_name=db_name)
    except _harness.E2ELockBusyError as exc:
        pytest.fail(str(exc), pytrace=False)
    try:
        if not e2e._schema_ready():
            pytest.skip('PostgreSQL/миграции истории недоступны (нужен make db-setup)')
        if e2e._foreign_worker_active():
            pytest.skip('Активен другой durable worker: остановите его, чтобы E2E не конкурировал')
        if _harness.port_busy(_harness.DEFAULT_PORT):
            pytest.skip(
                f'Порт {_harness.DEFAULT_PORT} занят другим процессом: '
                'E2E не останавливает чужие процессы; освободите порт и повторите'
            )

        try:
            with _harness.stack_processes() as running:
                yield running.worker
        finally:
            e2e._cleanup_database()
    finally:
        lock.release()


@pytest.fixture(autouse=True)
def reset_data(stack: subprocess.Popen[str]) -> None:
    """Очистить данные E2E-пользователя перед сценарием, не перезапуская стек."""
    del stack
    from tests.e2e import test_reflex_worker_acceptance as e2e  # noqa: PLC0415 - общий cleanup модуля

    e2e._cleanup_database()


def pytest_terminal_summary(terminalreporter: Any, exitstatus: int, config: Any) -> None:
    """Показать путь `.ui_tests/`, failure-артефакты и хвосты логов стека."""
    del config
    from tests.e2e import _harness  # noqa: PLC0415 - хук не должен тянуть harness при простом импорте conftest

    lines = _harness.format_terminal_summary(exitstatus=exitstatus)
    if not lines:
        return
    terminalreporter.write_line('')
    for line in lines:
        terminalreporter.write_line(line)
