"""E2E: Reflex UI + durable worker на живом PostgreSQL.

Сценарий проверяет именно worker-границу, а не только рендеринг:
    1. отдельный процесс worker'а захватывает запуск по lease и пишет журнал;
    2. Reflex UI принимает ход и читает `app.run_events` по курсору;
    3. финал и история (`app.messages`) доступны после перезагрузки страницы.

Модель не вызывается: worker заменён детерминированным `FakeExecutor`.
Тест пропускается без Docker/PostgreSQL/миграций, при живом чужом lease или занятом
порте 8913. Простаивающий `make worker` детектируется не полностью: если он уже
запущен, E2E может конкурировать за запуск — перед прогоном убедитесь, что worker один.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import os
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import asyncpg
import httpx
import pytest
from playwright.sync_api import (
    Locator,
    Page,
    TimeoutError as PlaywrightTimeoutError,
    expect,
    sync_playwright,
)

from src.ui_reflex.run import PREBUILT_INDEX, prebuilt_ready
from tests.support.visual_baseline import assert_screenshot, assert_screenshots_differ

if TYPE_CHECKING:
    from collections.abc import Coroutine, Iterator

    from playwright.sync_api import BrowserContext

pytestmark = pytest.mark.e2e

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_BASE_URL = 'http://localhost:8913'
_E2E_USER = 'e2e-reflex-user'
_E2E_USERNAME = 'e2e'
_E2E_PASSWORD = 'e2e-pass'  # noqa: S105 - тестовый пароль
#: Холодная prod-компиляция на NTFS занимает ~100 с; бюджет покрывает её,
#: иначе гейт падает не по коду, а по времени сборки фронтенда.
_SERVER_STARTUP_TIMEOUT_SEC = 300.0

#: Каталог диагностики E2E (`*.log`, скриншоты и тексты упавших сценариев).
_UI_TESTS_DIR = _PROJECT_ROOT / '.ui_tests'
_SERVER_LOG_PATH = _UI_TESTS_DIR / 'e2e-server.log'
_FAILURES_DIR = _UI_TESTS_DIR / 'failures'

#: Входы production-сборки фронтенда: если они не новее бандла, `--prebuilt`
#: безопасен; изменение любого файла возвращает полную сборку.
_PREBUILT_WATCH_DIRS = ('src/ui_reflex', 'assets')
_PREBUILT_WATCH_FILES = ('rxconfig.py', 'config/ui.toml')
_DEFAULT_DSN = 'postgresql+asyncpg://sisyphus_user:sisyphus_pass@localhost:5432/sisyphus_dev'

#: Вход идёт через HTTP-роут и reload: даём больше времени, чем обычной навигации.
_LOGIN_TIMEOUT_MS = 60_000

#: Проверка и инструментация Phoenix + холодные импорты LangChain на NTFS: 30 с
#: мало, worker должен иметь тот же запас, что и Reflex-сервер.
_WORKER_STARTUP_TIMEOUT_SEC = 120.0

#: `rx.text_area(value=..., on_change=...)` — это `DebounceInput` с таймаутом
#: 300 мс: состояние получает ввод только после паузы. Ждём этот интервал.
_COMPOSER_DEBOUNCE_MS = 300

#: Ожидание состояния входа перед снимком: ссылка регистрации приходит после
#: гидратации, иначе baseline фиксирует серверный дефолт на быстрой машине.
_AUTH_STATE_TIMEOUT_MS = 5_000

#: Что именно предлагает HITL-ветка `_fake_worker`: вызов внешнего инструмента
#: с аргументами; подпись карточки строится из `kind`/`tool`, а тело — из args.
_HITL_TOOL = 'mcp__e2e_demo_tool'
_HITL_ARG_VALUE = 'e2e-подтверждение'

#: Чужое предложение для проверки ACL нового маршрута: ни аргументов, ни id
#: пользователь не должен увидеть.
_FOREIGN_REVIEW_USER = 'e2e-foreign-review-user'
_FOREIGN_REVIEW_AFTER = '{"query": "чужой запрос, который нельзя показывать"}'
_FOREIGN_REVIEW_RATIONALE = 'чужое основание'


def _dotenv_dsn() -> str:
    """DSN из dotenv-файлов стенда: `environment/`, иначе legacy корневой `.env`.

    E2E проверяет ту же БД, что и приложение: путь берётся у общего загрузчика,
    а не из захардкоженного корневого файла.
    """
    from src.infrastructure.config.env import resolve_env_files  # noqa: PLC0415 - тяжёлый импорт не нужен модулю на уровне импорта
    from src.infrastructure.config.secrets import decrypt_value  # noqa: PLC0415 - нужен только при чтении файла

    for path in reversed(resolve_env_files()):
        for line in path.read_text(encoding='utf-8', errors='ignore').splitlines():
            name, separator, value = line.partition('=')
            if separator and name.strip() == 'DATABASE_URL':
                # Значение в файле может быть зашифровано (`enc:`): DSN нужен
                # открытым, иначе asyncpg не разберёт строку.
                return decrypt_value(value.strip().strip('"').strip("'"), name='DATABASE_URL')
    return ''


def _plain_dsn() -> str:
    """DSN без SQLAlchemy-драйвера."""
    dsn = os.getenv('DATABASE_URL', '').strip() or _dotenv_dsn() or _DEFAULT_DSN
    return dsn.replace('postgresql+asyncpg://', 'postgresql://').replace('postgresql+psycopg://', 'postgresql://')


def _run[T](coro: Coroutine[Any, Any, T]) -> T:
    """Выполнить корутину в селекторном цикле (psycopg/Windows-совместимость)."""
    return asyncio.run(coro, loop_factory=asyncio.SelectorEventLoop)


def _schema_ready() -> bool:
    """Проверить PostgreSQL и применённые миграции истории (иначе — skip, не падение)."""

    async def _check() -> bool:
        try:
            connection = await asyncpg.connect(dsn=_plain_dsn(), timeout=3.0)
        except OSError, asyncpg.PostgresError:
            return False
        try:
            row = await connection.fetchrow(
                "SELECT to_regclass('app.conversations') AS conversations, "
                "to_regclass('app.messages') AS messages, "
                "to_regclass('app.users') AS users"
            )
        except asyncpg.PostgresError:
            return False
        finally:
            await connection.close()
        return (
            row is not None
            and row['conversations'] is not None
            and row['messages'] is not None
            and row['users'] is not None
        )

    return _run(_check())


def _foreign_worker_active() -> bool:
    """Проверить живой lease чужого worker'а: он мог бы перехватить E2E-запуск."""

    async def _check() -> bool:
        connection = await asyncpg.connect(dsn=_plain_dsn(), timeout=3.0)
        try:
            row = await connection.fetchrow(
                """
                SELECT 1 AS busy
                FROM app.runs
                WHERE lease_expires_at > NOW()
                  AND leased_by IS NOT NULL
                  AND leased_by NOT LIKE 'e2e-%'
                LIMIT 1
                """
            )
        finally:
            await connection.close()
        return row is not None

    return _run(_check())


def _cleanup_database() -> None:
    """Удалить запуски, историю, память и профиль E2E-пользователя."""

    async def _clean() -> None:
        connection = await asyncpg.connect(dsn=_plain_dsn(), timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.sessions WHERE user_id = $1', _E2E_USER)
            await connection.execute('DELETE FROM app.message_feedback WHERE user_id = $1', _E2E_USER)
            await connection.execute('DELETE FROM app.user_llm_providers WHERE user_id = $1', _E2E_USER)
            await connection.execute(
                'DELETE FROM app.conversation_shares WHERE owner_user_id = $1',
                _E2E_USER,
            )
            # Решения каскадны от proposals, отдельного user_id у них нет.
            await connection.execute('DELETE FROM app.proposals WHERE user_id = $1', _E2E_USER)
            await connection.execute('DELETE FROM app.runs WHERE user_id = $1', _E2E_USER)
            await connection.execute('DELETE FROM app.conversations WHERE user_id = $1', _E2E_USER)
            await connection.execute('DELETE FROM app.memory_curation_jobs WHERE user_id = $1', _E2E_USER)
            await connection.execute('DELETE FROM app.memory_inbox WHERE user_id = $1', _E2E_USER)
            await connection.execute('DELETE FROM app.memory_workspace_events WHERE user_id = $1', _E2E_USER)
            await connection.execute('DELETE FROM app.memory_workspace_revisions WHERE user_id = $1', _E2E_USER)
            await connection.execute('DELETE FROM app.memory_workspace_state WHERE user_id = $1', _E2E_USER)
            # Настройки пользователя переживают сессии: без сброса палитра/локаль
            # предыдущего теста меняют следующий сценарий и visual-эталон.
            await connection.execute(
                'UPDATE app.users SET palette = NULL, locale = $2 WHERE user_id = $1',
                _E2E_USER,
                'ru',
            )
        finally:
            await connection.close()

    _run(_clean())


def _run_separate_loop(factory: Any) -> Any:
    """Выполнить корутину в отдельном потоке и вернуть результат или ошибку.

    Playwright держит свой event loop, поэтому запросы к БД нельзя выполнять в
    его потоке. `Future` передаёт исключение вызывающему, а timeout — это явная
    ошибка теста, а не молчаливый `None`.
    """

    async def _driver() -> Any:
        return await factory()

    future: Future[Any] = Future()

    def _target() -> None:
        try:
            future.set_result(asyncio.run(_driver()))
        except BaseException as exc:  # noqa: BLE001 - исключение передаётся в вызывающий поток
            future.set_exception(exc)

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    try:
        return future.result(timeout=15)
    except TimeoutError:
        raise AssertionError('отдельный event loop не завершился за 15 секунд') from None
    finally:
        thread.join(timeout=1)


def _expire_shares(conversation_id: str) -> None:
    """Сдвинуть активные ссылки разговора в прошлое (проверка TTL)."""

    async def _update() -> None:
        connection = await asyncpg.connect(dsn=_plain_dsn(), timeout=3.0)
        try:
            await connection.execute(
                """
                UPDATE app.conversation_shares
                SET expires_at = NOW() - INTERVAL '1 minute'
                WHERE conversation_id = $1 AND revoked_at IS NULL
                """,
                conversation_id,
            )
        finally:
            await connection.close()

    _run_separate_loop(_update)


def _feedback_rating(conversation_id: str) -> int:
    """Последняя сохранённая оценка разговора (`0`, если оценки нет)."""

    async def _fetch() -> int:
        connection = await asyncpg.connect(dsn=_plain_dsn(), timeout=3.0)
        try:
            row = await connection.fetchrow(
                """
                SELECT rating FROM app.message_feedback
                WHERE conversation_id = $1
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                conversation_id,
            )
        finally:
            await connection.close()
        return int(row['rating']) if row is not None else 0

    return cast('int', _run_separate_loop(_fetch))


def _latest_proposal() -> dict[str, str]:
    """Последнее предложение E2E-пользователя: id, run и статус решения."""

    async def _fetch() -> dict[str, str]:
        connection = await asyncpg.connect(dsn=_plain_dsn(), timeout=3.0)
        try:
            row = await connection.fetchrow(
                """
                SELECT proposal_id, run_id, conversation_id, status, section
                FROM app.proposals
                WHERE user_id = $1
                ORDER BY created_at DESC, action_index DESC
                LIMIT 1
                """,
                _E2E_USER,
            )
        finally:
            await connection.close()
        return {str(key): str(value) for key, value in dict(row).items()} if row is not None else {}

    return cast('dict[str, str]', _run_separate_loop(_fetch))


def _run_last_status(run_id: str) -> str:
    """Статус из последнего `run.terminal` журнала запуска (`''`, если события нет)."""

    async def _fetch() -> str:
        connection = await asyncpg.connect(dsn=_plain_dsn(), timeout=3.0)
        try:
            row = await connection.fetchrow(
                """
                SELECT payload->>'status' AS status
                FROM app.run_events
                WHERE run_id = $1 AND kind = 'run.terminal'
                ORDER BY seq DESC
                LIMIT 1
                """,
                run_id,
            )
        finally:
            await connection.close()
        return str(row['status'] or '') if row is not None else ''

    return cast('str', _run_separate_loop(_fetch))


def _latest_decision() -> dict[str, str]:
    """Последнее решение HITL E2E-пользователя из durable-журнала."""

    async def _fetch() -> dict[str, str]:
        connection = await asyncpg.connect(dsn=_plain_dsn(), timeout=3.0)
        try:
            row = await connection.fetchrow(
                """
                SELECT d.decision_id, d.proposal_id, d.actor_id, d.decision
                FROM app.decisions d
                JOIN app.proposals p ON p.proposal_id = d.proposal_id
                WHERE p.user_id = $1
                ORDER BY d.created_at DESC
                LIMIT 1
                """,
                _E2E_USER,
            )
        finally:
            await connection.close()
        return {str(key): str(value) for key, value in dict(row).items()} if row is not None else {}

    return cast('dict[str, str]', _run_separate_loop(_fetch))


def _seed_foreign_pending_proposal() -> tuple[str, str]:
    """Создать ожидающее предложение другого пользователя для проверки ACL.

    Доменные данные и запуск здесь не нужны для работы экрана, но `run_id` — внешний
    ключ: без строки запуска предложение вставить нельзя. Идентификаторы
    уникальны на прогон, поэтому соседние сценарии и общая dev-БД не мешают.
    """
    suffix = uuid4().hex[:12]
    proposal_id = f'prop-foreign-{suffix}'
    run_id = f'run-foreign-{suffix}'
    conversation_id = f'conv-foreign-{suffix}'

    async def _insert() -> None:
        connection = await asyncpg.connect(dsn=_plain_dsn(), timeout=3.0)
        try:
            await connection.execute(
                """
                INSERT INTO app.runs (run_id, conversation_id, thread_id, user_id, agent_id, status)
                VALUES ($1, $2, $2, $3, 'assistant', 'awaiting_decision')
                """,
                run_id,
                conversation_id,
                _FOREIGN_REVIEW_USER,
            )
            await connection.execute(
                """
                INSERT INTO app.proposals (
                    proposal_id, run_id, conversation_id, user_id, profile_id, section,
                    before_text, after_text, rationale, base_version, proposal_hash, status
                )
                VALUES ($1, $2, $3, $4, $4, 'mcp_tool', '', $5, $6, 1, $7, 'pending')
                """,
                proposal_id,
                run_id,
                conversation_id,
                _FOREIGN_REVIEW_USER,
                _FOREIGN_REVIEW_AFTER,
                _FOREIGN_REVIEW_RATIONALE,
                f'hash-{suffix}',
            )
        finally:
            await connection.close()

    _run_separate_loop(_insert)
    return proposal_id, run_id


def _delete_foreign_proposal(proposal_id: str, run_id: str) -> None:
    """Удалить только свои строки чужого пользователя после сценария."""

    async def _delete() -> None:
        connection = await asyncpg.connect(dsn=_plain_dsn(), timeout=3.0)
        try:
            await connection.execute('DELETE FROM app.proposals WHERE proposal_id = $1', proposal_id)
            await connection.execute('DELETE FROM app.runs WHERE run_id = $1', run_id)
        finally:
            await connection.close()

    _run_separate_loop(_delete)


def _proposal_status_by_id(proposal_id: str) -> str:
    """Статус предложения по идентификатору (`''`, если строки нет)."""

    async def _fetch() -> str:
        connection = await asyncpg.connect(dsn=_plain_dsn(), timeout=3.0)
        try:
            row = await connection.fetchrow(
                'SELECT status FROM app.proposals WHERE proposal_id = $1',
                proposal_id,
            )
        finally:
            await connection.close()
        return str(row['status']) if row is not None else ''

    return cast('str', _run_separate_loop(_fetch))


def _proposal_decisions(proposal_id: str) -> int:
    """Сколько решений записано по предложению: для проверки отказа чужому id."""

    async def _fetch() -> int:
        connection = await asyncpg.connect(dsn=_plain_dsn(), timeout=3.0)
        try:
            return int(
                await connection.fetchval(
                    'SELECT COUNT(*) FROM app.decisions WHERE proposal_id = $1',
                    proposal_id,
                )
                or 0
            )
        finally:
            await connection.close()

    return cast('int', _run_separate_loop(_fetch))


def _port_busy(port: int) -> bool:
    """Проверить, занят ли порт (не трогаем чужой сервер)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        return sock.connect_ex(('127.0.0.1', port)) == 0


def _env() -> dict[str, str]:
    """Окружение дочерних процессов: worker-режим и отдельный principal."""
    return {
        **os.environ,
        'SISYPHUS_RUN_EXECUTION_MODE': 'worker',
        # Короткий lease ускоряет кооперативную отмену: worker проверяет флаг
        # отмены на каждом heartbeat (lease/3), а не ждёт 10 секунд.
        'SISYPHUS_WORKER_LEASE_SECONDS': '6',
        # Файловая память в E2E не активна: честный disabled-экран не требует S3.
        'FILE_MEMORY_ENABLED': 'false',
        'SISYPHUS_REFLEX_USER_ID': _E2E_USER,
        'SISYPHUS_BOOTSTRAP_USERNAME': _E2E_USERNAME,
        'SISYPHUS_BOOTSTRAP_PASSWORD': _E2E_PASSWORD,
        'SISYPHUS_BOOTSTRAP_USER_ID': _E2E_USER,
        'PYTHONIOENCODING': 'utf-8',
        'PYTHONUNBUFFERED': '1',
    }


def _spawn(module: str, *args: str) -> subprocess.Popen[str]:
    """Запустить модуль отдельным процессом с общим окружением."""
    return subprocess.Popen(  # noqa: S603 - модуль задаёт сам тест, ввод пользователя не участвует
        [sys.executable, '-m', module, *args],
        cwd=_PROJECT_ROOT,
        env=_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding='utf-8',
        errors='replace',
        start_new_session=os.name != 'nt',
    )


_SERVER_LOG: list[str] = []


def _frontend_newer_than_bundle() -> bool:
    """Есть ли входы фронтенда новее production-бандла (нужна пересборка)."""
    index = _PROJECT_ROOT / PREBUILT_INDEX
    bundle_mtime = index.stat().st_mtime
    watched: list[Path] = [
        _PROJECT_ROOT / relative for relative in _PREBUILT_WATCH_FILES if (_PROJECT_ROOT / relative).is_file()
    ]
    for relative in _PREBUILT_WATCH_DIRS:
        root = _PROJECT_ROOT / relative
        if root.is_dir():
            watched.extend(path for path in root.rglob('*') if path.is_file() and '__pycache__' not in path.parts)
    return any(path.stat().st_mtime > bundle_mtime for path in watched)


def _use_prebuilt_frontend() -> bool:
    """Можно ли поднять E2E на готовом бандле без повторного build."""
    if os.getenv('SISYPHUS_E2E_REBUILD', '').strip().lower() in {'1', 'true', 'yes'}:
        return False
    if not prebuilt_ready(_PROJECT_ROOT):
        return False
    return not _frontend_newer_than_bundle()


def _drain_output(
    proc: subprocess.Popen[str],
    *,
    sink: list[str] | None = None,
    log_path: Path | None = None,
) -> None:
    """Читать stdout процесса в фоне, чтобы pipe не заполнился и не блокировал сервер."""
    if proc.stdout is None:
        return
    stream = proc.stdout
    target = sink if sink is not None else _SERVER_LOG
    if sink is None:
        target.clear()
    destination = log_path if log_path is not None else (_SERVER_LOG_PATH if sink is None else None)
    handle = None
    if destination is not None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        handle = destination.open('w', encoding='utf-8', errors='replace')

    def _reader() -> None:
        try:
            for line in stream:
                target.append(line)
                if len(target) > 2000:
                    del target[:1000]
                if handle is not None:
                    handle.write(line)
                    handle.flush()
        finally:
            if handle is not None:
                handle.write(
                    f'\n[e2e] stdout closed at {time.strftime("%Y-%m-%d %H:%M:%S")} returncode={proc.poll()}\n'
                )
                handle.close()

    threading.Thread(target=_reader, daemon=True).start()


def _save_failure_artifacts(pages: list[Page], errors: list[list[str]]) -> None:
    """Сохранить скриншот, URL и console-ошибки страниц упавшего сценария."""
    current = os.environ.get('PYTEST_CURRENT_TEST', 'unknown').split(' (', 1)[0]
    safe = re.sub(r'[^A-Za-z0-9_.-]+', '_', current.rsplit('::', 1)[-1])[:120] or 'test'
    _FAILURES_DIR.mkdir(parents=True, exist_ok=True)
    exc_type, exc, _tb = sys.exc_info()
    header = [
        f'test: {current}',
        f'error: {exc_type.__name__ if exc_type else "none"}: {exc}' if exc else 'error: unknown',
        f'server_log: {_SERVER_LOG_PATH}',
        '',
    ]
    for index, (page, sink) in enumerate(zip(pages, errors, strict=False)):
        suffix = f'-{index + 1}' if len(pages) > 1 else ''
        shot = _FAILURES_DIR / f'{safe}{suffix}.png'
        with contextlib.suppress(Exception):
            page.screenshot(path=str(shot), full_page=False, animations='disabled')
        lines = [*header, f'page: {index + 1}']
        with contextlib.suppress(Exception):
            lines.append(f'url: {page.url}')
        with contextlib.suppress(Exception):
            lines.append(f'title: {page.title()}')
        lines.append(f'screenshot: {shot}')
        lines.append('console_errors:')
        lines.extend(f'  - {item}' for item in sink)
        (_FAILURES_DIR / f'{safe}{suffix}.txt').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def _close_browser(browser: Any, pages: list[Page], errors: list[list[str]]) -> None:
    """Закрыть браузер; при активном исключении снять артефакты падения."""
    try:
        if sys.exc_info()[0] is not None:
            with contextlib.suppress(Exception):
                _save_failure_artifacts(pages, errors)
    finally:
        with contextlib.suppress(Exception):
            browser.close()


class _BrowserHandle:
    """Прокси браузера: `close()` в `finally` сохраняет артефакты при падении теста."""

    def __init__(self, browser: Any, pages: list[Page], errors: list[list[str]]) -> None:
        self._browser = browser
        self._pages = pages
        self._errors = errors

    def close(self) -> None:
        _close_browser(self._browser, self._pages, self._errors)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._browser, name)


def _wait_http_ready(proc: subprocess.Popen[str]) -> None:
    """Дождаться готовности Reflex-сервера или упасть с его логом."""
    deadline = time.monotonic() + _SERVER_STARTUP_TIMEOUT_SEC
    with httpx.Client(timeout=2.0, follow_redirects=True) as client:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                output = ''.join(_SERVER_LOG[-200:])
                raise AssertionError(f'Reflex-сервер завершился (лог: {_SERVER_LOG_PATH}): {output[-2000:]}')
            try:
                if client.get(_BASE_URL).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
    output = ''.join(_SERVER_LOG[-200:])
    raise AssertionError(
        f'Reflex-сервер не поднялся за {_SERVER_STARTUP_TIMEOUT_SEC:.0f} с (лог: {_SERVER_LOG_PATH}): {output[-2000:]}'
    )


def _wait_worker_ready(proc: subprocess.Popen[str]) -> None:
    """Дождаться строки о запуске worker'а (лог читается фоновым потоком)."""
    lines: queue.Queue[str] = queue.Queue()
    collected: list[str] = []

    def _drain() -> None:
        if proc.stdout is None:
            return
        for line in proc.stdout:
            lines.put(line)

    threading.Thread(target=_drain, daemon=True).start()
    deadline = time.monotonic() + _WORKER_STARTUP_TIMEOUT_SEC
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            while not lines.empty():
                collected.append(lines.get_nowait())
            raise AssertionError(f'E2E worker завершился: {"".join(collected)[-2000:]}')
        try:
            line = lines.get(timeout=0.5)
        except queue.Empty:
            continue
        collected.append(line)
        if 'durable worker' in line:
            return
    raise AssertionError(f'E2E worker не стартовал: {"".join(collected)[-2000:]}')


def _kill_port_listener() -> None:
    """Добить осиротевший uvicorn на порту E2E-стенда.

    `taskkill /T` не всегда успевает за ребёнком `reflex run`: процесс может
    пережить родителя и занять порт. Порт проверяется до старта, поэтому любой
    слушатель после teardown — наш.
    """
    if os.name != 'nt':
        return
    netstat = shutil.which('netstat') or 'netstat'
    # Вывод `netstat` — в консольной кодировке Windows, а не в UTF-8: без явной
    # пары `encoding`/`errors` чтение потока падает в фоновом reader-потоке, и
    # `stdout` приходит пустым — осиротевший uvicorn остался бы на порту.
    listing = subprocess.run(  # noqa: S603 - фиксированные аргументы
        [netstat, '-ano'],
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        check=False,
    ).stdout
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) < 5 or not parts[1].endswith(':8913') or parts[3] != 'LISTENING':
            continue
        with contextlib.suppress(OSError):
            taskkill = shutil.which('taskkill') or 'taskkill'
            subprocess.run(  # noqa: S603 - pid из системного netstat
                [taskkill, '/F', '/PID', parts[4]],
                capture_output=True,
                check=False,
            )


def _signal_process_group(pid: int, *, hard: bool = False) -> None:
    """Послать сигнал группе процессов; на Windows групп нет.

    Имена резолвятся `getattr`: typeshed объявляет `os.killpg` и
    `signal.SIGKILL` только для POSIX. Прямое обращение требует подавления
    `attr-defined`, а линтер Linux-гейта считает его неиспользуемым.
    """
    killpg = getattr(os, 'killpg', None)
    getpgid = getattr(os, 'getpgid', None)
    sig = getattr(signal, 'SIGKILL' if hard else 'SIGTERM', None)
    if killpg is None or getpgid is None or sig is None:
        return
    with contextlib.suppress(ProcessLookupError):
        killpg(getpgid(pid), sig)


def _stop(proc: subprocess.Popen[str] | None) -> None:
    """Остановить процесс вместе с дочерними (`reflex run` порождает uvicorn)."""
    if proc is None or proc.poll() is not None:
        return
    if os.name == 'nt':
        # `python -m src.ui_reflex.run` — обёртка над `reflex run`: terminate убил бы
        # только её, оставив uvicorn держать порт 8913.
        subprocess.run(  # noqa: S603 - pid получен от собственного процесса
            ['taskkill', '/F', '/T', '/PID', str(proc.pid)],  # noqa: S607 - системная утилита Windows
            capture_output=True,
            check=False,
        )
    else:
        _signal_process_group(proc.pid)
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        if os.name != 'nt':
            _signal_process_group(proc.pid, hard=True)
        proc.kill()
        proc.wait(timeout=10)


def _start_ui_server() -> subprocess.Popen[str]:
    """Поднять UI: готовый бандл (`--prebuilt`), если он свежий, иначе полный `reflex run`."""
    if _use_prebuilt_frontend():
        return _spawn('src.ui_reflex.run', '--prebuilt')
    return _spawn('src.ui_reflex.run')


@pytest.fixture(scope='session')
def stack() -> Iterator[subprocess.Popen[str]]:
    """Поднять Reflex-сервер и fake worker один раз на сессию; убрать за собой.

    Сервер и worker не зависят от данных конкретного сценария, поэтому
    перезапускать их на каждый тест — это 13 одинаковых стартов (больше десяти
    минут прогона). Изоляция обеспечивается `reset_data`: он чистит строки
    E2E-пользователя перед каждым тестом, а браузерный контекст создаётся
    заново.
    """
    if not _schema_ready():
        pytest.skip('PostgreSQL/миграции истории недоступны (нужен make db-setup)')
    if _foreign_worker_active():
        pytest.skip('Активен другой durable worker: остановите его, чтобы E2E не конкурировал')
    if _port_busy(8913):
        pytest.skip('Порт 8913 занят: остановите запущенный Reflex и повторите')

    _cleanup_database()
    server: subprocess.Popen[str] | None = None
    worker: subprocess.Popen[str] | None = None
    try:
        server = _start_ui_server()
        _drain_output(server, log_path=_SERVER_LOG_PATH)
        _wait_http_ready(server)
        worker = _spawn('tests.e2e._fake_worker')
        _wait_worker_ready(worker)
        yield worker
    finally:
        _stop(worker)
        _stop(server)
        # Осиротевший backend занял бы порт для следующего прогона.
        _kill_port_listener()
        _cleanup_database()


@pytest.fixture(autouse=True)
def reset_data(stack: subprocess.Popen[str]) -> None:
    """Очистить данные E2E-пользователя перед сценарием, не перезапуская стек."""
    del stack
    _cleanup_database()


def _composer(page: Page) -> Locator:
    """Поле сообщения по стабильному `data-chat-input`, а не по placeholder."""
    return page.locator('[data-chat-input]')


def _transcript(page: Page) -> Locator:
    """Лента сообщений: не смешивать с записями скрытой колонки истории."""
    return page.locator('[data-transcript]')


def _assert_memory_headline(page: Page) -> None:
    """`h1` памяти — заголовок файлового раздела, ровно один на экране."""
    expect(page.get_by_role('heading', level=1)).to_have_count(1)
    expect(page.get_by_role('heading', level=1, name='Память', exact=True)).to_be_visible()


_CHAT_URL = re.compile(r'/chat/([0-9a-zA-Z_-]+)$')


def _current_conversation_id(page: Page) -> str | None:
    """Идентификатор открытого разговора: из URL, иначе из шторки истории.

    От 105em колонка истории видна постоянно и дублирует строки шторки, поэтому
    строку ищем внутри открытой шторки `[data-chat-history]`, а не глобально.
    Сначала берём адрес разговора: после отправки хода он всегда `/chat/<id>`.
    """
    match = _CHAT_URL.search(page.url)
    if match:
        return str(match.group(1))
    page.locator('[data-history-trigger]').click()
    drawer = page.locator('[data-chat-history]')
    conversation = drawer.locator('[data-conversation]').first
    expect(conversation).to_be_visible()
    return conversation.get_attribute('data-conversation')


def _cancel_run(page: Page) -> Locator:
    """Кнопка отмены запуска по стабильному `data-action`, а не по подписи i18n."""
    return page.locator('[data-action="cancel-run"]')


def _fill_composer(page: Page, prompt: str) -> None:
    """Заполнить композер и дождаться доставки значения в состояние.

    `DebounceInput` отправляет `on_change` через 300 мс после последнего ввода.
    Отправка формы читает DOM, но черновик и SPA-переходы должны видеть уже
    применённое состояние, поэтому после ввода ждём конец debounce, а не
    произвольный запас.
    """
    field = _composer(page)
    expect(field).to_be_visible()
    # Контролируемое поле с debounce: поздний ответ `on_load` может вернуть
    # пустое состояние уже после `fill`. Повторяем ввод, пока состояние не
    # догонит DOM, — иначе тест проверяет скорость машины, а не отправку.
    for _ in range(3):
        field.fill(prompt)
        page.wait_for_timeout(_COMPOSER_DEBOUNCE_MS + 100)
        if field.input_value() == prompt:
            break
    expect(field).to_have_value(prompt)


def _send_support_message(page: Page, prompt: str) -> None:
    """Отправить ход из плавающего виджета, не задевая композер основного экрана."""
    field = page.locator('[data-support-widget] [data-chat-input]')
    for _ in range(3):
        field.fill(prompt)
        page.wait_for_timeout(_COMPOSER_DEBOUNCE_MS + 100)
        if field.input_value() == prompt:
            break
    expect(field).to_have_value(prompt)
    field.press('Enter')


def _send_message(page: Page, prompt: str) -> None:
    """Отправить сообщение из textarea: Enter после доставки значения в state."""
    _fill_composer(page, prompt)
    _composer(page).press('Enter')


def _assert_composer_enter_semantics(page: Page) -> None:
    """Enter отправляет, Shift+Enter переносит строку, после отправки поле пустое."""
    # Переход в чат клиентский: композер «Сегодня» виден до монтирования
    # маршрута, и ввод в переходную разметку теряется на замене узла. Поэтому
    # семантику проверяем на поле, которое уже принадлежит панели чата.
    expect(page).to_have_url(f'{_BASE_URL}/chat')
    field = page.locator('[data-chat-panel] [data-chat-input]')
    expect(field).to_be_visible()
    expect(field).to_have_attribute('data-chat-input', 'true')
    # Ввод посимвольно и с паузами: `fill` и мгновенный Shift+Enter попадают
    # между `on_change` DebounceInput и применением состояния, и первая строка
    # теряется — это гонка теста, а не поведение пользователя.
    field.click()
    page.keyboard.type('первая строка')
    page.wait_for_timeout(_COMPOSER_DEBOUNCE_MS + 100)
    field.press('Shift+Enter')
    page.wait_for_timeout(_COMPOSER_DEBOUNCE_MS + 100)
    page.keyboard.type('вторая строка')
    page.wait_for_timeout(_COMPOSER_DEBOUNCE_MS + 100)
    expect(field).to_have_value('первая строка\nвторая строка')

    prompt = f'проверка Enter {int(time.time())}'
    _fill_composer(page, prompt)
    field.press('Enter')
    expect(page.get_by_text(f'e2e-ответ: {prompt}', exact=False)).to_be_visible()
    expect(field).to_have_value('')


def _assert_shortcut_keeps_draft(page: Page) -> None:
    """Alt+3 меняет раздел через SPA: окно и черновик чата переживают переход."""
    _nav(page, 'chat').click()
    field = _composer(page)
    draft = f'черновик до Alt+3 {int(time.time())}'
    _fill_composer(page, draft)
    page.evaluate('() => { window.__sis_shortcut_no_reload = true; }')
    page.keyboard.press('Alt+3')
    expect(page.get_by_role('heading', name='История', exact=True)).to_be_visible()
    assert page.evaluate('() => window.__sis_shortcut_no_reload === true'), 'Alt+3 перезагрузил страницу'
    expect(page).to_have_url(f'{_BASE_URL}/history')
    page.keyboard.press('Alt+4')
    expect(field).to_be_visible()
    expect(field).to_have_value(draft)
    field.fill('')


def _assert_no_horizontal_overflow(page: Page, *, where: str) -> None:
    """Экран не требует горизонтального скролла на текущем viewport."""
    with contextlib.suppress(PlaywrightTimeoutError):
        page.wait_for_function(
            '() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1',
            timeout=5_000,
        )
    overflow = cast(
        'int',
        page.evaluate('() => document.documentElement.scrollWidth - document.documentElement.clientWidth'),
    )
    assert overflow <= 1, f'{where}: горизонтальный overflow {overflow}px'


def _assert_mobile_layout(page: Page) -> None:
    """390 px: композер виден, чат и справка не уезжают в горизонтальный скролл."""
    page.set_viewport_size({'width': 390, 'height': 820})

    page.goto(f'{_BASE_URL}/chat', wait_until='domcontentloaded')
    field = _composer(page)
    expect(field).to_be_visible()
    _assert_no_horizontal_overflow(page, where='чат')
    box = field.bounding_box()
    assert box is not None
    assert box['width'] > 0, box
    assert box['x'] >= -0.5, box
    assert box['x'] + box['width'] <= 390.5, box

    page.goto(f'{_BASE_URL}/docs', wait_until='domcontentloaded')
    expect(page.get_by_text('Оглавление', exact=True)).to_be_visible()
    page.locator('[data-doc]').first.click()
    expect(page.locator('#docs-content')).to_be_visible()
    _assert_no_horizontal_overflow(page, where='справка')
    page.set_viewport_size({'width': 1280, 'height': 720})


def _assert_sections_smoke(page: Page) -> None:
    """Memory/MCP/Docs/Settings открываются и показывают рабочий экран."""
    _nav(page, 'memory').click()
    _assert_memory_headline(page)
    # Без FILE_MEMORY_ENABLED раздел показывает честное выключенное состояние,
    # а не пустую память или v1-карточки кандидатов.
    expect(page.locator('[data-memory-disabled="true"]')).to_be_visible()
    expect(page.get_by_text('Память выключена', exact=True)).to_be_visible()
    expect(page.get_by_text('Файловая память выключена настройкой установки.', exact=True)).to_be_visible()
    expect(page.get_by_role('button', name='Подтвердить', exact=True)).to_have_count(0)

    _nav(page, 'mcp').click()
    expect(page.get_by_role('heading', name='Подключения', exact=True)).to_be_visible()
    mcp_form = page.get_by_placeholder('Имя (a-z, 0-9, _, -)')
    expect(mcp_form.or_(page.get_by_text('Пользовательские MCP-коннекторы выключены', exact=False))).to_be_visible()

    _nav(page, 'docs').click()
    expect(page.get_by_role('heading', name='Документация', exact=True)).to_be_visible()
    expect(page.locator('[data-doc]').first).to_be_visible()

    # «Настройки» не пункт сайдбара: вход — меню аккаунта в футере рейла.
    _open_account_menu(page)
    page.locator('[data-profile-menu-item="settings"]').click()
    expect(page.get_by_role('heading', name='Настройки', exact=True)).to_be_visible()
    expect(page.get_by_role('heading', name='Данные и удаление', exact=True)).to_be_visible()
    expect(page.get_by_role('button', name='Удалить аккаунт', exact=True)).to_be_visible()


def _assert_live_run_reload(page: Page, *, prompt: str, answer: str) -> None:
    """Reload во время живого run возвращает в тот же разговор и продолжает ленту."""
    _nav(page, 'chat').click()
    _send_message(page, prompt)
    expect(page).to_have_url(re.compile(rf'{re.escape(_BASE_URL)}/chat/[0-9a-f]{{32}}'))
    expect(_transcript(page).get_by_text(prompt, exact=True).first).to_be_visible()
    expect(page.get_by_text('работа ещё идёт', exact=False)).to_be_visible()
    # Статус берётся из `app.runs`: после claim это `running`, а не «подготовка».
    busy = page.get_by_text('выполняется', exact=True)
    expect(busy.first).to_be_visible()
    live_url = page.url

    page.reload(wait_until='domcontentloaded')
    expect(page).to_have_url(live_url)
    # После reload статус также восстанавливается из снимка запуска.
    busy = page.get_by_text('выполняется', exact=True)
    expect(busy.first).to_be_visible()
    expect(_cancel_run(page)).to_be_enabled()
    expect(_transcript(page).get_by_text(prompt, exact=True).first).to_be_visible()
    expect(page.get_by_text('работа ещё идёт', exact=False)).to_be_visible()
    expect(page.get_by_text(answer, exact=False)).to_be_visible(timeout=60_000)
    expect(page.get_by_role('log').get_by_text(prompt, exact=True)).to_have_count(1)


def _assert_cancel_slow_run(page: Page, *, prompt: str) -> None:
    """Cancel останавливает живой запуск, статус терминален, ввод разблокирован."""
    _nav(page, 'chat').click()
    _send_message(page, prompt)
    # Частичная дельта означает, что worker уже захватил запуск: отмена будет
    # кооперативной, а не «терминальный статус без владельца».
    expect(page.get_by_text('работа ещё идёт', exact=False)).to_be_visible()
    field = _composer(page)
    # Поле не блокируется: пока агент работает, сообщение встаёт в очередь.
    expect(field).to_be_enabled()
    # При пустом поле единственная главная кнопка — Stop.
    expect(_cancel_run(page)).to_be_visible()
    expect(page.locator('[data-composer-dock] [data-action="send"]')).to_have_count(0)
    # Непустой черновик превращает ту же кнопку в отправку/очередь, а Stop скрывает.
    field.fill('уточнение к шагу')
    page.wait_for_timeout(_COMPOSER_DEBOUNCE_MS + 100)
    expect(page.locator('[data-composer-dock] [data-action="send"]')).to_be_visible()
    expect(_cancel_run(page)).to_have_count(0)
    field.fill('')
    page.wait_for_timeout(_COMPOSER_DEBOUNCE_MS + 100)
    expect(_cancel_run(page)).to_be_visible()

    _cancel_run(page).click()
    expect(page.locator('[data-terminal-status="cancelled"]').first).to_be_visible(timeout=30_000)
    expect(field).to_be_enabled()
    expect(page.get_by_text('e2e-ответ: ', exact=False)).to_have_count(0)

    follow_up = f'после отмены {int(time.time())}'
    _fill_composer(page, follow_up)
    field.press('Enter')
    expect(page.get_by_text(f'e2e-ответ: {follow_up}', exact=False)).to_be_visible()


def _assert_activity_block(page: Page) -> None:
    """Шаги — часть ленты: до ответа, свёрнуты в строку, раскрытие с клавиатуры.

    Группа — нативный `<details>`: раскрытие не требует серверного раундтрипа,
    а каждая группа раскрывается независимо. Проверяется порядок чтения:
    вопрос пользователя → шаги запуска → ответ этого же запуска.
    """
    page.set_viewport_size({'width': 375, 'height': 820})
    groups = page.locator('[data-transcript] [data-activity="true"]')
    # В ленте уже может быть восстановленная группа прошлого хода: считаем шаги
    # относительно неё, а не абсолютным числом.
    baseline = groups.count()
    prompt = f'tool: проверка действий {int(time.time())}'
    _send_message(page, prompt)

    expect(groups).to_have_count(baseline + 1)
    bar = groups.last
    expect(bar).to_be_visible()
    box = bar.bounding_box()
    assert box is not None
    assert box['height'] <= 52, box

    run_id = bar.get_attribute('data-run-id')
    details = page.locator(f'[id="activity-details-{run_id}"]')
    assert details.evaluate('(el) => el.open') is False
    bar.focus()
    page.keyboard.press('Enter')
    assert details.evaluate('(el) => el.open') is True
    # Раскрытие показывает именно шаги: строка адресуема `data-step`.
    expect(details.locator('[data-step]')).to_have_count(1)
    expect(details.get_by_text('Поиск в памяти завершён', exact=False).first).to_be_visible()
    details.get_by_text('Поиск в памяти завершён', exact=False).first.click()
    expect(details.get_by_text('проверка действий', exact=False).first).to_be_visible()
    expect(details.get_by_text('Найдено 2 подтверждённые записи.', exact=False).first).to_be_visible()
    overflow = page.evaluate(
        """() => {
            const t = document.querySelector('[data-transcript="true"]');
            return {scrollWidth: t.scrollWidth, clientWidth: t.clientWidth, scrollLeft: t.scrollLeft};
        }"""
    )
    assert overflow['scrollWidth'] <= overflow['clientWidth'], overflow
    assert overflow['scrollLeft'] == 0, overflow

    expect(page.get_by_text(f'e2e-ответ: {prompt}', exact=False)).to_be_visible()
    assert bar.evaluate(
        """(group) => {
            const answers = document.querySelectorAll('[data-message="assistant"]');
            const answer = answers[answers.length - 1];
            return Boolean(answer) && Boolean(group.compareDocumentPosition(answer) & Node.DOCUMENT_POSITION_FOLLOWING);
        }"""
    ), 'шаги должны стоять до ответа своего запуска'
    assert bar.evaluate(
        """(group) => {
            const questions = document.querySelectorAll('[data-message="user"]');
            const question = questions[questions.length - 1];
            return Boolean(question) && Boolean(question.compareDocumentPosition(group) & Node.DOCUMENT_POSITION_FOLLOWING);
        }"""
    ), 'вопрос пользователя должен стоять до шагов'

    _send_message(page, f'tool-error: проверка ошибки {int(time.time())}')
    # Новый ход не закрывает прошлую группу: шаги первого хода остаются на месте.
    expect(groups).to_have_count(baseline + 2)
    first_run_id = groups.nth(baseline).get_attribute('data-run-id')
    first_details = page.locator(f'[id="activity-details-{first_run_id}"]')
    expect(groups.nth(baseline)).to_be_visible()
    expect(first_details.locator('[data-step]')).to_have_count(1)
    expect(groups.last.get_by_text('Сбой: источник недоступен', exact=False)).to_be_visible()

    # Раскрытие независимо: открытие второй группы не меняет первую.
    last_run_id = groups.last.get_attribute('data-run-id')
    last_details = page.locator(f'[id="activity-details-{last_run_id}"]')
    first_open_before = details.evaluate('(el) => el.open')
    assert last_details.evaluate('(el) => el.open') is False
    groups.last.focus()
    page.keyboard.press('Enter')
    assert last_details.evaluate('(el) => el.open') is True
    assert details.evaluate('(el) => el.open') is first_open_before


def _nav(page: Page, section: str) -> Locator:
    """Навигация по стабильному `data-nav`, а не по видимой подписи.

    Подпись и `aria_label` — часть дизайна и меняются; `data-nav` — контракт
    между навигацией (сайдбар и шапка) и тестом.
    """
    return page.locator(f'[data-nav="{section}"]')


def _open_account_menu(page: Page) -> None:
    """Открыть меню аккаунта в футере рейла: триггер подписан доступным именем."""
    page.get_by_role('button', name='Аккаунт и настройки', exact=True).click()
    expect(page.locator('[data-profile-menu="true"]')).to_be_visible()


def _login(page: Page) -> None:
    """Войти bootstrap-пользователем E2E через HttpOnly-сессию.

    Форма входа отправляет пароль в HTTP-роут (`fetch`), сервер ставит HttpOnly
    cookie и страница перезагружается. Поэтому ждём именно кнопку формы, а не
    состояние «уже вошли»: после reload `on_load` поднимет principal из cookie.
    """
    login = page.get_by_placeholder('Логин')
    expect(login).to_be_visible()
    login.fill(_E2E_USERNAME)
    page.get_by_placeholder('Пароль').fill(_E2E_PASSWORD)
    submit = page.get_by_role('button', name='Войти', exact=True)
    expect(submit).to_be_visible()
    expect(submit).to_be_enabled()
    submit.click()
    expect(page.get_by_role('heading', name='Сегодня', exact=True)).to_be_visible(timeout=_LOGIN_TIMEOUT_MS)


def _assert_tokens_resolved(page: Page) -> None:
    """Проверить, что семантические токены и заливка акцента доехали до DOM.

    `getComputedStyle().getPropertyValue()` для custom property возвращает уже
    подставленное значение: HEX-токен приходит литералом, а подмена
    `--accent-9` бренд-цветом видна только в вычисленном стиле.
    """
    resolved: dict[str, str] | None = page.evaluate(
        """() => {
            const theme = document.querySelector('.radix-themes');
            if (!theme) return null;
            const style = getComputedStyle(theme);
            return {
                text: style.getPropertyValue('--sis-text-primary').trim(),
                selection: style.getPropertyValue('--sis-selection-bg').trim(),
                solid: style.getPropertyValue('--sis-accent-solid').trim(),
                accent9: style.getPropertyValue('--accent-9').trim(),
            };
        }"""
    )

    assert resolved is not None, 'Theme-узел .radix-themes не найден'
    assert resolved['text'].startswith('#'), resolved['text']
    assert len(resolved['text']) == 7, resolved['text']
    assert resolved['selection'].startswith('#'), resolved['selection']
    assert resolved['accent9'] == resolved['solid'], 'заливка Radix-акцента не заменена бренд-цветом'

    # Тёмная тема: `RadixThemesColorModeProvider` ставит класс `dark` на корень
    # Radix, поэтому проверяем переключение на самом узле темы.
    modes: dict[str, str] | None = page.evaluate(
        """() => {
            const theme = document.querySelector('.radix-themes');
            if (!theme) return null;
            const read = () => {
                const style = getComputedStyle(theme);
                return {
                    text: style.getPropertyValue('--sis-text-primary').trim(),
                    accent9: style.getPropertyValue('--accent-9').trim(),
                    background: style.backgroundColor,
                };
            };
            const light = read();
            theme.classList.add('dark');
            const dark = read();
            theme.classList.remove('dark');
            return {
                light_text: light.text,
                light_accent9: light.accent9,
                light_background: light.background,
                dark_text: dark.text,
                dark_accent9: dark.accent9,
                dark_background: dark.background,
            };
        }"""
    )

    assert modes is not None
    assert modes['dark_text'], 'тёмные значения токенов не объявлены'
    assert modes['dark_text'] != modes['light_text']
    assert modes['dark_accent9'] != modes['light_accent9']
    assert modes['dark_background'] != modes['light_background']


#: Alt+4 и Alt+M в одной задаче: на «Сегодня» уже есть поле ввода, поэтому фокус
#: до перерисовки раздела остаётся в уходящем узле. Коды те же, что у реального
#: нажатия, — проверяется обработчик `assets/shortcuts.js`.
_PRESS_ALT_4_THEN_M = """() => {
  const fire = (code, key) => window.dispatchEvent(
    new KeyboardEvent('keydown', {code, key, altKey: true, bubbles: true, cancelable: true}),
  );
  fire('Digit4', '4');
  fire('KeyM', 'm');
}"""


def _assert_shortcuts(page: Page) -> None:
    """Проверить глобальные горячие клавиши на живом DOM.

    Alt+4/Alt+3 переключают раздел через серверное состояние, Alt+M ставит
    фокус в поле сообщения. Проверка ловит и незагруженный asset, и потерянные
    `data-*`-атрибуты компонентов.

    Гонка: фокус, поставленный в поле уходящего раздела, теряется вместе с его
    разметкой, и `activeElement` остаётся на `body`. Оба нажатия отправляются в
    одной задаче, чтобы попасть в это окно гарантированно, а не по таймингу
    машины; затем проверяется фокус уже после отрисовки раздела «Чат».
    """
    page.evaluate(_PRESS_ALT_4_THEN_M)
    expect(page.locator('[data-chat-panel="true"]')).to_be_visible()
    expect(_composer(page)).to_be_focused()

    page.keyboard.press('Alt+3')
    expect(page.get_by_role('heading', name='История', exact=True)).to_be_visible()
    # Реальные нажатия подряд, без ожидания раздела между ними.
    page.keyboard.press('Alt+4')
    page.keyboard.press('Alt+M')
    expect(page.locator('[data-chat-panel="true"]')).to_be_visible()
    expect(_composer(page)).to_be_focused()
    page.keyboard.press('Alt+1')
    expect(page.get_by_role('heading', name='Сегодня', exact=True)).to_be_visible()


def _assert_nav_geometry(page: Page) -> None:
    """Пункты сайдбара стоят на одной оси, без отрицательных margin Radix."""
    rows = page.evaluate(
        """() => ['today', 'chat', 'memory', 'mcp'].map((nav) => {
            const el = document.querySelector(`[data-nav="${nav}"]`);
            if (!el) return {nav, missing: true};
            const rect = el.getBoundingClientRect();
            const text = el.querySelector('.rt-Text')?.getBoundingClientRect();
            return {nav, x: rect.x, textX: text?.x ?? null, height: rect.height,
                    margin: getComputedStyle(el).margin};
        })"""
    )
    assert rows, 'sidebar navigation is empty'
    assert not any(row.get('missing') for row in rows), rows
    base = rows[0]
    for row in rows[1:]:
        assert abs(row['x'] - base['x']) <= 1, rows
        assert abs(row['textX'] - base['textX']) <= 1, rows
        assert row['height'] >= 31, rows
        assert row['margin'] == '0px', rows


def _assert_docs_geometry(page: Page) -> None:
    """Строки справки не пересекаются, читаемы и прижаты влево."""
    rows = page.evaluate(
        """() => Array.from(document.querySelectorAll('[data-doc]')).map((el) => {
            const rect = el.getBoundingClientRect();
            const text = el.querySelector('.rt-Text')?.getBoundingClientRect();
            return {x: rect.x, y: rect.y, width: rect.width, height: rect.height,
                    textX: text?.x ?? null, font: parseFloat(getComputedStyle(el).fontSize)};
        })"""
    )
    assert rows, 'docs navigation is empty'
    for previous, current in itertools.pairwise(rows):
        assert current['y'] >= previous['y'] + previous['height'], rows
    for row in rows:
        assert row['height'] >= 34, rows
        assert row['font'] >= 14, rows
        assert row['textX'] is not None, rows
        assert row['textX'] < row['x'] + row['width'] / 2, rows


def _assert_section_deep_links(page: Page) -> None:
    """Каждый раздел открывается по прямому URL, Back возвращает на предыдущий."""
    page.goto(f'{_BASE_URL}/today', wait_until='domcontentloaded')
    expect(page.get_by_role('heading', name='Сегодня', exact=True)).to_be_visible()
    page.goto(f'{_BASE_URL}/profile/settings', wait_until='domcontentloaded')
    expect(page.get_by_role('heading', name='Настройки', exact=True)).to_be_visible()
    page.go_back(wait_until='domcontentloaded')
    expect(page.get_by_role('heading', name='Сегодня', exact=True)).to_be_visible()
    page.goto(f'{_BASE_URL}/memory', wait_until='domcontentloaded')
    _assert_memory_headline(page)
    page.goto(f'{_BASE_URL}/mcp', wait_until='domcontentloaded')
    expect(page.get_by_role('heading', name='Подключения', exact=True)).to_be_visible()
    page.goto(f'{_BASE_URL}/docs', wait_until='domcontentloaded')
    expect(page.get_by_role('heading', name='Документация', exact=True)).to_be_visible()
    page.goto(f'{_BASE_URL}/unknown-path', wait_until='domcontentloaded')
    expect(page).to_have_url(f'{_BASE_URL}/today')
    expect(page.get_by_role('heading', name='Сегодня', exact=True)).to_be_visible()


def _assert_chat_deep_link(page: Page, *, prompt: str, answer: str) -> None:
    """Прямой URL разговора восстанавливает историю; неизвестный id уводит в историю.

    История разговоров живёт в шторке (постоянной колонки в чате нет), поэтому
    список открывается триггером, а не ищется в DOM напрямую.
    """
    page.locator('[data-history-trigger]').click()
    conversation_id = _current_conversation_id(page)
    assert conversation_id
    page.goto(f'{_BASE_URL}/chat/{conversation_id}', wait_until='domcontentloaded')
    expect(_transcript(page).get_by_text(prompt, exact=True).first).to_be_visible()
    expect(page.get_by_text(answer, exact=False)).to_be_visible()

    page.goto(f'{_BASE_URL}/chat/unknown-conversation', wait_until='domcontentloaded')
    expect(page).to_have_url(f'{_BASE_URL}/history')
    expect(page.get_by_text('Разговор недоступен.', exact=True)).to_be_visible()


def _assert_mcp_and_settings_smoke(page: Page) -> None:
    """MCP и настройки открываются без реального коннектора; тема и профиль целы."""
    page.goto(f'{_BASE_URL}/mcp', wait_until='domcontentloaded')
    expect(page.get_by_role('heading', name='Подключения', exact=True)).to_be_visible()
    mcp_form = page.get_by_placeholder('Имя (a-z, 0-9, _, -)')
    expect(mcp_form.or_(page.get_by_text('Пользовательские MCP-коннекторы выключены', exact=False))).to_be_visible()
    _assert_no_horizontal_overflow(page, where='MCP')

    page.goto(f'{_BASE_URL}/profile/settings', wait_until='domcontentloaded')
    expect(page.get_by_role('heading', name='Настройки', exact=True)).to_be_visible()
    # Токены темы и тёмный режим проверяются на живом DOM настроек.
    _assert_tokens_resolved(page)
    expect(page.get_by_role('heading', name='Данные и удаление', exact=True)).to_be_visible()
    expect(page.get_by_role('button', name='Удалить аккаунт', exact=True)).to_be_visible()
    _assert_no_horizontal_overflow(page, where='настройки')


def _assert_language_switch_only_in_settings(page: Page) -> None:
    """Переключатель языка живёт в настройках и не дублируется на других экранах."""
    page.goto(f'{_BASE_URL}/profile/settings', wait_until='domcontentloaded')
    expect(page.get_by_role('heading', name='Настройки', exact=True)).to_be_visible()

    language_switch = page.locator('[data-locale-switch="true"]')
    expect(language_switch).to_be_visible()
    expect(language_switch.get_by_text('Язык интерфейса', exact=True)).to_be_visible()
    for code in ('ru', 'en'):
        expect(language_switch.locator(f'[data-locale-option="{code}"]')).to_be_visible()

    for route in (f'{_BASE_URL}/today', f'{_BASE_URL}/chat'):
        page.goto(route, wait_until='domcontentloaded')
        expect(page.locator('[data-locale-switch="true"]')).to_have_count(0)
        expect(page.get_by_text('Язык интерфейса', exact=True)).to_have_count(0)


def _assert_sticky_panels(page: Page) -> None:
    """Sticky: шапка и сайдбар не двигаются при прокрутке внутреннего контейнера.

    Скроллер раздела — `[data-workspace-scroll]`, а не `window`: проверка
    прокручивает именно его и убеждается, что контент реально сдвинулся, иначе
    «sticky» прошёл бы и без прокрутки.
    """
    page.set_viewport_size({'width': 1280, 'height': 600})
    page.goto(f'{_BASE_URL}/docs', wait_until='domcontentloaded')
    doc_row = page.locator('[data-doc="02-chat.md"]')
    expect(doc_row).to_be_visible()
    doc_row.click()
    content = page.locator('#docs-content')
    expect(content).to_be_visible()

    header = page.locator('[data-header]')
    sidebar = page.locator('[data-sidebar]')
    scroll = page.locator('[data-workspace-scroll="true"]')
    expect(scroll).to_be_visible()

    metrics = scroll.evaluate(
        '(el) => ({scrollHeight: el.scrollHeight, clientHeight: el.clientHeight, scrollTop: el.scrollTop})'
    )
    assert metrics['scrollHeight'] > metrics['clientHeight'] + 20, metrics
    assert metrics['scrollTop'] == 0, metrics

    header_before = header.bounding_box()
    sidebar_before = sidebar.bounding_box()
    content_before = content.bounding_box()
    scroll.evaluate('(el) => { el.scrollTop = el.scrollHeight; }')
    page.wait_for_timeout(100)

    scrolled = scroll.evaluate('(el) => el.scrollTop')
    assert scrolled > 0, 'внутренний скроллер не прокрутился'
    header_after = header.bounding_box()
    sidebar_after = sidebar.bounding_box()
    content_after = content.bounding_box()
    assert header_before is not None
    assert sidebar_before is not None
    assert content_before is not None
    assert header_after is not None
    assert sidebar_after is not None
    assert content_after is not None
    assert abs(header_after['y'] - header_before['y']) < 1, (header_before, header_after)
    assert abs(sidebar_after['y'] - sidebar_before['y']) < 1, (sidebar_before, sidebar_after)
    # Контент уехал вверх ровно на величину прокрутки, а не остался на месте.
    assert content_after['y'] < content_before['y'] - min(scrolled, 50), (content_before, content_after, scrolled)

    scroll.evaluate('(el) => { el.scrollTop = 0; }')
    page.set_viewport_size({'width': 1280, 'height': 720})


def _assert_chat_composer_pinned(page: Page) -> None:
    """Длинная лента прокручивается внутри транскрипта, композер остаётся в вьюпорте."""
    page.set_viewport_size({'width': 1280, 'height': 420})
    _nav(page, 'chat').click()
    field = _composer(page)
    expect(field).to_be_visible()

    for index in range(3):
        prompt = f'pin-лента {index} {int(time.time() * 1000)}'
        _send_message(page, prompt)
        expect(page.get_by_text(f'e2e-ответ: {prompt}', exact=False)).to_be_visible()

    transcript = page.locator('[data-transcript="true"]')
    composer = page.locator('[data-composer-dock="true"]')
    expect(transcript).to_be_visible()
    expect(composer).to_be_visible()
    metrics = transcript.evaluate('(el) => ({scrollHeight: el.scrollHeight, clientHeight: el.clientHeight})')
    assert metrics['scrollHeight'] > metrics['clientHeight'] + 20, metrics

    composer_before = composer.bounding_box()
    assert composer_before is not None
    transcript.evaluate('(el) => { el.scrollTop = el.scrollHeight; }')
    page.wait_for_timeout(100)
    scrolled = transcript.evaluate('(el) => el.scrollTop')
    assert scrolled > 0, 'транскрипт не прокрутился'

    composer_after = composer.bounding_box()
    assert composer_after is not None
    assert abs(composer_after['y'] - composer_before['y']) < 1, (composer_before, composer_after)
    assert composer_after['y'] >= 0, composer_after
    assert composer_after['y'] + composer_after['height'] <= 420.5, composer_after
    expect(field).to_be_visible()
    page.set_viewport_size({'width': 1280, 'height': 720})


#: Ширины, на которых форма и панели разделов раньше уходили под обрезку.
_SECTION_WIDTHS: tuple[int, ...] = (1024, 1280, 1440, 1600)

#: Замер: продуктовая колонка (`main`), узкие колонки разделов и скроллер.
_SECTION_GEOMETRY_JS = """
() => {
  const main = document.querySelector('main');
  const scroll = document.querySelector('[data-workspace-scroll]');
  if (!main || !scroll) return {missing: true};
  const rect = (el) => { const r = el.getBoundingClientRect(); return {left: r.left, right: r.right, width: r.width}; };
  const input = document.querySelector('#llm-provider-base-url');
  return {
    main: rect(main),
    columns: Array.from(document.querySelectorAll('[data-narrow-column]')).map(rect),
    providerInput: input ? rect(input) : null,
    scrollWidth: scroll.scrollWidth,
    clientWidth: scroll.clientWidth,
  };
}
"""


def _section_geometry_violations(route: str, width: int, data: dict[str, Any]) -> list[str]:
    """Нарушения инварианта «контент раздела внутри продуктовой колонки»."""
    if data.get('missing'):
        return [f'{route}@{width}: кадр раздела не найден']
    main = data['main']
    violations = [f'{route}@{width}: нет узких колонок'] if not data['columns'] else []
    for column in data['columns']:
        if column['left'] < main['left'] - 1 or column['right'] > main['right'] + 1:
            violations.append(f'{route}@{width}: колонка {column} вне main {main}')
    provider = data.get('providerInput')
    if provider is not None and (provider['left'] < main['left'] - 1 or provider['right'] > main['right'] + 1):
        violations.append(f'{route}@{width}: поле провайдера {provider} вне main {main}')
    if data['scrollWidth'] > data['clientWidth'] + 1:
        violations.append(f'{route}@{width}: горизонтальный скролл {data["scrollWidth"]}>{data["clientWidth"]}')
    return violations


def _assert_sections_fit_product_column(page: Page) -> None:
    """Настройки и профиль помещаются в колонку на ноутбучных ширинах.

    Проверяется причина дефекта, а не симптом: узкая колонка обязана сжиматься
    внутри `main`, а не выходить за него фиксированной Radix-шириной. Заодно
    контролируется отсутствие горизонтального скролла и доступность правого
    поля формы провайдера.
    """
    violations: list[str] = []
    for width in _SECTION_WIDTHS:
        page.set_viewport_size({'width': width, 'height': 900})
        for route in ('/profile/settings',):
            page.goto(f'{_BASE_URL}{route}', wait_until='domcontentloaded')
            expect(page.locator('[data-workspace-scroll]')).to_be_visible()
            expect(page.locator('[data-narrow-column]').first).to_be_visible()
            violations.extend(_section_geometry_violations(route, width, page.evaluate(_SECTION_GEOMETRY_JS)))
    assert violations == [], violations


def _assert_terminal_status_survives_reload(
    page: Page,
    *,
    prompt: str,
    badge: str,
    notice: str,
    cancel: bool = False,
) -> None:
    """Терминальный статус и причина восстанавливаются из durable-записей.

    `fail:` даёт терминальный `failed`, `slow:` + отмена — `cancelled`; после
    перезагрузки экран обязан показать фактический статус, а не «готов».
    """
    _nav(page, 'chat').click()
    _send_message(page, prompt)
    if cancel:
        expect(page.get_by_text('работа ещё идёт', exact=False)).to_be_visible()
        _cancel_run(page).click()
    expected_status = 'cancelled' if cancel else 'failed'
    terminal = page.locator(f'[data-terminal-status="{expected_status}"]').filter(has_text=notice).first
    expect(terminal).to_be_visible(timeout=60_000)
    badge_node = page.locator('[data-status-badge]')
    expect(badge_node).to_contain_text(badge)

    page.reload(wait_until='domcontentloaded')

    expect(page.get_by_role('log').get_by_text(prompt, exact=True)).to_have_count(1)
    expect(page.locator('[data-status-badge]')).to_contain_text(badge)
    # Исход остаётся inline-строкой под репликой и после reload; верхний баннер
    # его не дублирует, поэтому роль alert не требуется.
    expect(page.locator(f'[data-terminal-status="{expected_status}"]').filter(has_text=notice).first).to_be_visible()


def _assert_mobile_navigation(page: Page) -> None:
    """Узкий экран: постоянный сайдбар скрыт, навигация живёт в drawer."""
    page.set_viewport_size({'width': 390, 'height': 820})
    expect(page.locator('[data-sidebar]')).to_be_hidden()
    mobile_menu = page.locator('[data-mobile-menu]')
    expect(mobile_menu).to_be_visible()
    mobile_menu.click()
    drawer = page.locator('[data-mobile-nav]')
    expect(drawer).to_be_visible()
    expect(drawer.locator('[data-nav="today"]')).to_be_visible()
    drawer.locator('[data-nav="chat"]').click()
    expect(_composer(page)).to_be_visible()
    expect(drawer).to_be_hidden()
    # Повторный клик по текущему разделу тоже закрывает drawer.
    mobile_menu.click()
    expect(drawer).to_be_visible()
    drawer.locator('[data-nav="chat"]').click()
    expect(drawer).to_be_hidden()
    page.set_viewport_size({'width': 1280, 'height': 720})


def _assert_navigation_links(page: Page) -> None:
    """Ссылки рейла и шапки, чтение справки и переход к чату."""
    page.goto(_BASE_URL, wait_until='domcontentloaded')
    expect(page.get_by_role('heading', name='Сегодня', exact=True)).to_be_visible()
    # Иконка — часть контракта пункта меню; подпись видна в развёрнутом виде.
    expect(_nav(page, 'today').locator('svg').first).to_be_visible()
    toggle = page.locator('[data-sidebar-toggle]')
    expect(toggle).to_have_attribute('aria-expanded', 'true')
    expect(_nav(page, 'today').get_by_text('Сегодня', exact=True)).to_be_visible()
    toggle.click()
    expect(toggle).to_have_attribute('aria-expanded', 'false')
    expect(_nav(page, 'today').get_by_text('Сегодня', exact=True)).to_be_hidden()
    toggle.click()
    expect(toggle).to_have_attribute('aria-expanded', 'true')
    # Меню аккаунта живёт в футере рейла: аватар открывает поповер, а не переход.
    _open_account_menu(page)
    expect(page.locator('[data-profile-menu-item="settings"]')).to_be_visible()
    expect(page.locator('[data-profile-menu-item="logout"]')).to_be_visible()
    page.locator('[data-profile-menu-item="settings"]').click()
    expect(page.get_by_role('heading', name='Настройки', exact=True)).to_be_visible()
    _nav(page, 'docs').click()
    expect(page.get_by_role('heading', name='Документация', exact=True)).to_be_visible()
    _assert_docs_geometry(page)
    # Первый документ открыт автоматически; выбираем другой, чтобы событие
    # open_doc наблюдаемо завершилось до повторного клика по разделу.
    expect(page.locator('#docs-content')).to_be_visible()
    doc_rows = page.locator('[data-doc]')
    second_doc = doc_rows.nth(1)
    expect(second_doc).to_be_visible()
    second_path = second_doc.get_attribute('data-doc')
    assert second_path
    second_doc.click()
    expect(page.locator('#docs-content')).to_have_attribute('data-doc-path', second_path)
    expect(page.get_by_text('Раздел не выбран', exact=False)).not_to_be_visible()
    # Повторный клик по «Документация» возвращает к оглавлению.
    _nav(page, 'docs').click()
    expect(page.get_by_text('Раздел не выбран', exact=False)).to_be_visible()
    page.locator('[data-doc]').first.click()
    expect(page.locator('#docs-content')).to_be_visible()
    # Ссылка внутри страницы открывает соседний файл, а не несуществующий маршрут.
    page.locator('#docs-content').get_by_role('link', name='Чат', exact=True).first.click()
    expect(page.locator('#docs-content').get_by_role('heading', name='Чат', exact=True)).to_be_visible()
    _assert_sticky_panels(page)
    _nav(page, 'history').click()
    expect(page.get_by_role('heading', name='История', exact=True)).to_be_visible()
    _nav(page, 'chat').click()
    expect(_composer(page)).to_be_visible()


def _assert_anonymous_share(context: BrowserContext, share_url: str, prompt: str) -> None:
    """Ссылка — capability: контекст без cookie открывает срез без входа."""
    browser = context.browser
    assert browser is not None
    anonymous_context = browser.new_context()
    anonymous = anonymous_context.new_page()
    try:
        anonymous.goto(share_url, wait_until='domcontentloaded')
        expect(anonymous.get_by_text(prompt, exact=True).first).to_be_visible()
        expect(anonymous.get_by_text('Войдите, чтобы открыть ссылку.', exact=True)).to_have_count(0)
    finally:
        anonymous_context.close()


def _assert_share_flow(  # noqa: PLR0915 - линейный протокол ссылки: TTL/продление/отзыв
    page: Page,
    context: BrowserContext,
    *,
    prompt: str,
    answer: str,
) -> None:
    """Ссылка живёт 24 часа: истечение, продление, read-only и отзыв."""
    conversation_id = _current_conversation_id(page)
    assert conversation_id
    page.get_by_role('button', name='Поделиться', exact=True).click()
    link = page.locator('[data-share-url]')
    expect(link).to_be_visible()
    share_url = link.inner_text().strip()
    assert f'{_BASE_URL}/share/' in share_url

    shared = context.new_page()
    try:
        shared.goto(share_url, wait_until='domcontentloaded')
        expect(shared.get_by_text('Просмотр разговора по ссылке', exact=True)).to_be_visible()
        expect(shared.get_by_text(prompt, exact=True).first).to_be_visible()
        expect(shared.get_by_text(answer, exact=False)).to_be_visible()
        # Read-only: композера и действий владельца на странице нет.
        expect(shared.locator('[data-chat-input]')).to_have_count(0)
        expect(shared.get_by_role('button', name='Поделиться', exact=True)).to_have_count(0)

        _assert_anonymous_share(context, share_url, prompt)

        # TTL истёк: старая ссылка сообщает «недействительна» и не показывает текст.
        _expire_shares(conversation_id)
        shared.goto(share_url, wait_until='domcontentloaded')
        expect(shared.get_by_text('Ссылка недействительна.', exact=True)).to_be_visible()
        expect(shared.get_by_text(prompt, exact=False)).to_have_count(0)
    finally:
        shared.close()

    # Владелец продлевает ссылку: тот же URL снова работает.
    page.locator('[data-share-action="extend"]').first.click()
    expect(page.get_by_text('Ссылка продлена до', exact=False)).to_be_visible()

    renewed = context.new_page()
    try:
        renewed.goto(share_url, wait_until='domcontentloaded')
        expect(renewed.get_by_text(prompt, exact=True).first).to_be_visible()
    finally:
        renewed.close()

    revoke_trigger = page.locator('[data-share-action="revoke"]').first
    revoke_trigger.click()
    confirm = page.locator('[data-share-action="revoke-confirm"]')
    expect(confirm).to_be_visible()
    page.get_by_role('button', name='Отмена', exact=True).click()
    expect(confirm).to_be_hidden()

    revoke_trigger.click()
    expect(confirm).to_be_visible()
    confirm.click()
    expect(page.get_by_text('Отозвано ссылок: 1.', exact=True)).to_be_visible()

    revoked = context.new_page()
    try:
        revoked.goto(share_url, wait_until='domcontentloaded')
        expect(revoked.get_by_text('Просмотр недоступен', exact=True)).to_be_visible()
        expect(revoked.get_by_text(prompt, exact=False)).to_have_count(0)
    finally:
        revoked.close()


def _assert_feedback(page: Page) -> None:
    """Лайк сохраняется в БД и восстанавливается после reload; повтор снимает его."""
    conversation_id = _current_conversation_id(page)
    assert conversation_id
    # Оценка читается из истории только на deep-link: `/chat` после reload
    # открывает пустой экран, и проверять там восстановление нечего.
    if f'/chat/{conversation_id}' not in page.url:
        page.goto(f'{_BASE_URL}/chat/{conversation_id}', wait_until='domcontentloaded')
    up = page.locator('[data-feedback="up"]').last
    expect(up).to_be_visible()
    up.click()
    expect(up).to_have_attribute('aria-pressed', 'true')
    assert _feedback_rating(conversation_id) == 1

    page.reload(wait_until='domcontentloaded')
    page.wait_for_timeout(2000)
    restored = page.locator('[data-feedback="up"]').last
    expect(restored).to_have_attribute('aria-pressed', 'true')
    assert _feedback_rating(conversation_id) == 1

    restored.click()
    expect(page.locator('[data-feedback="up"]').last).to_have_attribute('aria-pressed', 'false')
    assert _feedback_rating(conversation_id) == 0


def _assert_approval_geometry(card: Locator, button: Locator) -> None:
    """Карточка HITL не клипует ряд действий, а кнопка сохраняет 44 px."""
    card_box = card.bounding_box()
    button_box = button.bounding_box()
    assert card_box is not None
    assert button_box is not None
    # Карточка не сжимается внутри дока (Radix Card клипует overflow): иначе
    # кнопки 44 px и нижний отступ обрезались бы при раскрытом diff и последствии.
    assert not card.evaluate('(el) => el.scrollHeight > el.clientHeight + 1')
    assert button_box['height'] >= 44, button_box
    assert button_box['y'] + button_box['height'] <= card_box['y'] + card_box['height'], (button_box, card_box)


def _assert_hitl_decision(page: Page, *, decision: str) -> None:
    """Карточка HITL: решение подтверждает или отклоняет внешний вызов.

    Проверяется не рендер, а durable-исход: статус предложения и последний
    `run.terminal` после продолжения worker'ом.
    """
    assert decision in {'approve', 'reject'}
    _nav(page, 'chat').click()
    prompt = f'hitl: внешний вызов {int(time.time() * 1000)}'
    _send_message(page, prompt)

    expect(page.get_by_text('Требуется подтверждение', exact=True)).to_be_visible(timeout=60_000)
    dock = page.locator('[data-approvals="true"]')
    expect(dock).to_be_visible()
    card = dock.locator('.rt-Card').filter(has_text=_HITL_TOOL)
    expect(card).to_be_visible()
    expect(card.get_by_text('Внешний вызов', exact=True)).to_be_visible()
    expect(card.get_by_text(f'Инструмент: {_HITL_TOOL}', exact=True)).to_be_visible()
    # Аргументы — данные карточки, а не отдельный diff «Было/Стало».
    expect(card.get_by_text(_HITL_ARG_VALUE, exact=False)).to_be_visible()
    # На паузе ожидания Stop не конкурирует с решением; отправка пустого поля выключена.
    expect(page.locator('[data-action="cancel-run"]')).to_have_count(0)
    expect(page.locator('[data-composer-dock] [data-action="send"]')).to_be_disabled()
    # Решение показывает единственная поверхность — док карточек, а не артефакт в ленте.
    expect(page.locator('[data-answer-artifact]')).to_have_count(0)

    approved = decision == 'approve'
    action = 'Подтвердить' if approved else 'Отклонить'
    action_button = card.get_by_role('button', name=action, exact=True)
    _assert_approval_geometry(card, action_button)
    action_button.click()

    # Решение показывается квитанцией в ленте и продолжением запуска, а не
    # дублирующим верхним баннером (особенно зелёным при отказе).
    expect(dock).to_have_count(0)
    expect(page.locator('[data-approval-receipt]').first).to_be_visible(timeout=60_000)
    # Журнал продолжается после решения: финал приходит из worker'а, а не из UI.
    expect(page.get_by_text(f'e2e-hitl: продолжение завершено: {decision}', exact=True)).to_be_visible(timeout=60_000)
    receipt_text = 'Подтверждено' if approved else 'Отклонено'
    expect(page.locator('[data-approval-receipt]').filter(has_text=receipt_text).first).to_be_visible(timeout=60_000)

    proposal = _latest_proposal()
    assert proposal, 'предложение HITL не сохранилось'
    assert proposal['section'] == 'mcp_tool', proposal
    assert proposal['status'] == ('approved' if approved else 'rejected'), proposal
    assert _run_last_status(proposal['run_id']) == 'completed', proposal

    recorded = _latest_decision()
    assert recorded, 'решение HITL не записано в журнал'
    assert recorded['proposal_id'] == proposal['proposal_id'], recorded
    assert recorded['actor_id'] == _E2E_USER, recorded
    assert recorded['decision'] == decision, recorded

    conversation_id = _current_conversation_id(page)
    assert conversation_id, 'разговор HITL не закреплён в URL'
    page.goto(f'{_BASE_URL}/chat/{conversation_id}', wait_until='domcontentloaded')
    expect(page.locator('[data-approval-receipt]').filter(has_text=receipt_text).first).to_be_visible(timeout=60_000)


def _assert_color_mode(page: Page, mode: str) -> None:
    """Дождаться применения системной темы на корне Radix.

    `appearance='inherit'` означает, что класс `dark` ставит провайдер Radix по
    `prefers-color-scheme`; без проверки класса тёмный снимок мог бы оказаться
    копией светлого.
    """
    page.wait_for_function(
        """(expected) => {
            const theme = document.querySelector('.radix-themes');
            if (!theme) return false;
            const dark = theme.classList.contains('dark');
            return expected === 'dark' ? dark : !dark;
        }""",
        arg=mode,
        timeout=10_000,
    )


def _wait_auth_state(page: Page) -> None:
    """Дождаться состояния карточки входа перед снимком.

    Ссылка регистрации приходит из `registration_available`, то есть уже после
    гидратации. Кадр до неё фиксирует серверный дефолт, и baseline зависел бы
    от скорости машины. Выключенная регистрация — тоже валидное состояние:
    ожидание ограничено и его истечение не ошибка.
    """
    with contextlib.suppress(PlaywrightTimeoutError):
        page.get_by_text('Зарегистрироваться').wait_for(state='visible', timeout=_AUTH_STATE_TIMEOUT_MS)


def _assert_login_visual_modes(page: Page) -> None:
    """Светлый и тёмный вход: оба снимка против baseline и не дубли друг друга."""
    _wait_auth_state(page)
    assert_screenshot(page, 'login-light')
    page.emulate_media(color_scheme='dark')
    _assert_color_mode(page, 'dark')
    assert_screenshot(page, 'login-dark')
    assert_screenshots_differ('login-light', 'login-dark')
    page.emulate_media(color_scheme='light')
    _assert_color_mode(page, 'light')


def _assert_chat_welcome_visual_modes(page: Page) -> None:
    """Пустой новый чат: снимки welcome-режима в светлой и тёмной теме."""
    _nav(page, 'chat').click()
    new_chat = page.locator('[data-action="new-chat"]')
    expect(new_chat).to_be_visible()
    new_chat.click()
    welcome = page.locator('[data-mode="welcome"]')
    expect(welcome).to_be_visible()
    # При включённом support_assistant продукт показывает две опции — переключатель
    # виден; модель ждём до снимка, её подпись приходит тем же on_load.
    expect(page.locator('[data-agent-switcher]')).to_be_visible()
    expect(page.locator('[data-agent-pill]')).to_have_count(2)
    # Холодный каталог может сначала опрашивать capability провайдера с таймаутом.
    expect(page.locator('[data-composer-settings]')).to_contain_text('·', timeout=30_000)

    assert_screenshot(page, 'chat-welcome-light')
    page.emulate_media(color_scheme='dark')
    _assert_color_mode(page, 'dark')
    assert_screenshot(page, 'chat-welcome-dark')
    assert_screenshots_differ('chat-welcome-light', 'chat-welcome-dark')
    page.emulate_media(color_scheme='light')
    _assert_color_mode(page, 'light')


def _open_two_pages(playwright: Any) -> tuple[Any, Page, Page, list[str], list[str]]:
    """Открыть два независимых контекста: сессии и вкладки не делят состояние."""
    browser = playwright.chromium.launch()
    pages: list[Page] = []
    errors: list[list[str]] = []
    for _ in range(2):
        context = browser.new_context()
        page = context.new_page()
        page.set_default_timeout(45_000)
        console_errors: list[str] = []
        page.on(
            'console',
            lambda message, sink=console_errors: sink.append(message.text) if message.type == 'error' else None,
        )
        page.on('pageerror', lambda error, sink=console_errors: sink.append(str(error)))
        pages.append(page)
        errors.append(console_errors)
    guarded = _BrowserHandle(browser, pages, errors)
    return guarded, pages[0], pages[1], errors[0], errors[1]


def _open_page(playwright: Any) -> tuple[Any, Any, Any, list[str]]:
    """Открыть браузер, контекст и страницу с журналом console/page errors."""
    browser = playwright.chromium.launch()
    context = browser.new_context()
    page = context.new_page()
    page.set_default_timeout(45_000)
    console_errors: list[str] = []
    page.on('console', lambda message: console_errors.append(message.text) if message.type == 'error' else None)
    page.on('pageerror', lambda error: console_errors.append(str(error)))
    guarded = _BrowserHandle(browser, [page], [console_errors])
    return guarded, context, page, console_errors


@pytest.mark.visual
def test_visual_baselines_light_and_dark(stack: subprocess.Popen[str]) -> None:
    """Скриншоты входа и welcome-чата в обеих темах против записанных baseline.

    Отдельный тест, потому что визуальный регресс зависит от шрифтов и
    рендеринга хоста: его можно исключить (`-m "not visual"`), не теряя
    функциональные проверки входа и навигации.
    """
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _assert_login_visual_modes(page)
            _login(page)
            _assert_chat_welcome_visual_modes(page)
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_login_theme_shortcuts_and_navigation(stack: subprocess.Popen[str]) -> None:
    """Вход, семантические токены, горячие клавиши, deep links и навигация."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _assert_tokens_resolved(page)
            _assert_shortcuts(page)
            _assert_nav_geometry(page)
            _assert_section_deep_links(page)
            _assert_navigation_links(page)
            _assert_mobile_navigation(page)
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_worker_mode_streams_answer_and_restores_history(stack: subprocess.Popen[str]) -> None:
    """Submit → worker → журнал → UI; после reload история и шаги читаются из durable-записей."""
    del stack
    prompt = f'tool: Покажи профиль e2e-worker-{int(time.time())}'
    answer = f'e2e-ответ: {prompt}'

    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _nav(page, 'chat').click()
            _assert_composer_enter_semantics(page)
            _send_message(page, prompt)
            expect(page.get_by_text(answer, exact=False)).to_be_visible()
            expect(_transcript(page).get_by_text(prompt, exact=True).first).to_be_visible()

            page.reload(wait_until='domcontentloaded')
            _nav(page, 'chat').click()
            expect(_transcript(page).get_by_text(prompt, exact=True).first).to_be_visible()
            _transcript(page).get_by_text(prompt, exact=True).first.click()
            expect(_transcript(page).get_by_text(prompt, exact=True).first).to_be_visible()
            expect(page.get_by_text(answer, exact=False)).to_be_visible()
            # Шаги последнего завершённого хода восстанавливаются из журнала
            # после reload, а не исчезают вместе с live-проекцией.
            expect(page.locator('[data-transcript] [data-activity="true"]')).to_have_count(1)

            _assert_feedback(page)
            _assert_chat_composer_pinned(page)
            _assert_activity_block(page)
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_share_capability_and_chat_deep_link(stack: subprocess.Popen[str]) -> None:
    """Ссылка — read-only capability; прямой URL разговора восстанавливает историю."""
    del stack
    prompt = f'Поделись разговором e2e-share-{int(time.time())}'
    answer = f'e2e-ответ: {prompt}'

    with sync_playwright() as playwright:
        browser, context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _nav(page, 'chat').click()
            _send_message(page, prompt)
            expect(page.get_by_text(answer, exact=False)).to_be_visible()

            _assert_share_flow(page, context, prompt=prompt, answer=answer)
            _assert_chat_deep_link(page, prompt=prompt, answer=answer)
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def _live_marker(page: Page) -> None:
    """Поставить JS-маркер: он переживает SPA-дельты, но не перезагрузку страницы."""
    page.evaluate("window.__sisyphusLiveMarker = 'kept'")


def _assert_no_reload(page: Page) -> None:
    """Проверить, что лента обновлялась без перезагрузки документа."""
    assert page.evaluate('window.__sisyphusLiveMarker') == 'kept'


def _login_both(pages: tuple[Page, Page]) -> None:
    """Войти в обоих контекстах: у каждого своя HttpOnly-сессия."""
    for page in pages:
        page.goto(_BASE_URL, wait_until='domcontentloaded')
        _login(page)


def _open_live_pair(playwright: Any, *, prompt: str) -> tuple[Any, Page, Page, list[str], list[str], str]:
    """Приготовить два окна: B создаёт разговор, A открывает его по URL."""
    browser, page_b, page_a, errors_b, errors_a = _open_two_pages(playwright)
    _login_both((page_b, page_a))
    _nav(page_b, 'chat').click()
    _send_message(page_b, prompt)
    expect(page_b.get_by_text(f'e2e-ответ: {prompt}', exact=False)).to_be_visible(timeout=60_000)
    conversation_id = _current_conversation_id(page_b)
    assert conversation_id, 'разговор не закреплён в URL'
    page_a.goto(f'{_BASE_URL}/chat/{conversation_id}', wait_until='domcontentloaded')
    expect(_transcript(page_a).get_by_text(prompt, exact=True).first).to_be_visible(timeout=60_000)
    _live_marker(page_a)
    return browser, page_b, page_a, errors_b, errors_a, conversation_id


def test_second_window_turn_and_answer_appear_without_reload(stack: subprocess.Popen[str]) -> None:
    """Завершённый ход из второго клиента виден первому без reload.

    Evidence LIVE-02: watcher замечает новый `active_run`, перечитывает историю
    и дочитывает журнал; маркер окна доказывает отсутствие перезагрузки.
    """
    del stack
    first = f'e2e-live-first-{int(time.time())}'
    second = f'e2e-live-second-{int(time.time())}'
    answer = f'e2e-ответ: {second}'

    with sync_playwright() as playwright:
        browser, page_b, page_a, errors_b, errors_a, _conversation_id = _open_live_pair(playwright, prompt=first)
        try:
            _send_message(page_b, second)

            expect(_transcript(page_a).get_by_text(second, exact=True).first).to_be_visible(timeout=60_000)
            expect(page_a.get_by_text(answer, exact=False)).to_be_visible(timeout=60_000)
            _assert_no_reload(page_a)
            expect(page_a.locator('[data-connection-badge]')).to_have_count(0)
            assert not errors_a, errors_a[:5]
            assert not errors_b, errors_b[:5]
        finally:
            browser.close()


def test_second_window_streams_slow_run_without_reload(stack: subprocess.Popen[str]) -> None:
    """Поток `slow:` из второго клиента виден первому до финала.

    Отдельный сценарий: attach к активному запуску — другая обязанность, чем
    приём уже завершённого хода. Evidence LIVE-03.
    """
    del stack
    prompt = f'slow: второй клиент {int(time.time())}'
    answer = f'e2e-ответ: {prompt}'

    with sync_playwright() as playwright:
        browser, page_b, page_a, errors_b, errors_a, _conversation_id = _open_live_pair(
            playwright,
            prompt=f'e2e-live-base-{int(time.time())}',
        )
        try:
            _send_message(page_b, prompt)

            expect(page_a.get_by_text('e2e-медленный ответ', exact=False)).to_be_visible(timeout=60_000)
            expect(page_a.get_by_text(answer, exact=False)).to_be_visible(timeout=90_000)
            _assert_no_reload(page_a)
            assert not errors_a, errors_a[:5]
            assert not errors_b, errors_b[:5]
        finally:
            browser.close()


def test_second_window_approve_updates_first_window_card(stack: subprocess.Popen[str]) -> None:
    """Approve во втором клиенте убирает карточку и показывает продолжение в первом.

    Evidence LIVE-04: A ничего не делает после открытия, поэтому единственный
    источник правды — state-endpoint и история.
    """
    del stack
    prompt = f'hitl: синхронизация карточки {int(time.time() * 1000)}'

    with sync_playwright() as playwright:
        browser, page_b, page_a, errors_b, errors_a = _open_two_pages(playwright)
        try:
            _login_both((page_b, page_a))
            _nav(page_b, 'chat').click()
            _send_message(page_b, prompt)
            expect(page_b.get_by_text('Требуется подтверждение', exact=True)).to_be_visible(timeout=60_000)
            conversation_id = _current_conversation_id(page_b)
            assert conversation_id, 'разговор не закреплён в URL'

            page_a.goto(f'{_BASE_URL}/chat/{conversation_id}', wait_until='domcontentloaded')
            dock = page_a.locator('[data-approvals="true"]')
            expect(dock).to_be_visible(timeout=60_000)
            expect(dock.get_by_text(_HITL_TOOL, exact=False).first).to_be_visible()
            expect(dock.get_by_text(_HITL_ARG_VALUE, exact=False)).to_be_visible()
            _live_marker(page_a)

            page_b.locator('[data-approvals="true"]').get_by_role('button', name='Подтвердить', exact=True).click()

            expect(dock).to_have_count(0, timeout=60_000)
            expect(
                page_a.get_by_text('e2e-hitl: продолжение завершено: approve', exact=True),
            ).to_be_visible(timeout=60_000)
            expect(page_a.locator('[data-status-badge]').get_by_text('завершён', exact=True)).to_be_visible()
            _assert_no_reload(page_a)

            proposal = _latest_proposal()
            assert proposal, 'предложение HITL не сохранилось'
            assert _proposal_status_by_id(proposal['proposal_id']) == 'approved'
            assert not errors_a, errors_a[:5]
            assert not errors_b, errors_b[:5]
        finally:
            browser.close()


_SOCKET_URL = 'ws://localhost:8913/_event/?EIO=4&transport=websocket'
_EVENT_NAMESPACE = '/_event'
_SOCKET_TIMEOUT_SEC = 10.0


async def _issue_session(origin: str) -> tuple[str, str]:
    """Обменять 0.12-сессию до сокета: JSON POST выдаёт cookie и client token.

    Барьер Origin стоит на event-сокете, поэтому POST не является проверкой
    origin: чужой origin тоже получает сессию, но не может её использовать.
    """
    async with httpx.AsyncClient(base_url=_BASE_URL, timeout=10.0) as client:
        response = await client.post('/_reflex/session', json={}, headers={'Origin': origin})
    response.raise_for_status()
    token = response.json().get('client_token')
    if not isinstance(token, str) or not token:
        raise AssertionError('session endpoint не вернул client_token')
    # По plain HTTP сервер ставит и `__Host-`, и запасную cookie; браузер
    # отбрасывает Secure-вариант, поэтому raw-клиент повторяет именно запасную.
    pairs = [header.split(';', 1)[0].strip() for header in response.headers.get_list('set-cookie')]
    cookies = [pair for pair in pairs if pair and not pair.startswith('__Host-')] or pairs
    if not cookies:
        raise AssertionError('session endpoint не выдал session cookie')
    return token, '; '.join(cookies)


async def _recv_socketio(socket: Any, prefix: str) -> str:
    """Дождаться Socket.IO-пакета с префиксом, отвечая на Engine.IO ping.

    Истечение дедлайна — сбой теста, а не исход безопасности: `wait_for` кидает
    `TimeoutError`, и он перепаковывается в `AssertionError` на месте.
    """
    not_received = f'не дождались Socket.IO-пакета {prefix!r}'
    deadline = time.monotonic() + _SOCKET_TIMEOUT_SEC
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            packet = await asyncio.wait_for(socket.recv(), timeout=remaining)
        except TimeoutError as exc:
            raise AssertionError(not_received) from exc
        text = packet.decode() if isinstance(packet, bytes) else packet
        if text.startswith(prefix):
            return str(text)
        if text == '2':
            await socket.send('3')
    raise AssertionError(not_received)


async def _socket_handshake(origin: str) -> str:
    """Полный не-браузерный протокол 0.12 и классификация Origin-барьера.

    `POST /_reflex/session` выдаёт cookie и client token; сокет подключается с
    namespace `/_event`, auth-payload `{"token": ...}` и cookie, после чего
    событие `ping` обязано вернуть `pong`. Чужой origin отсекается на handshake
    (400/403) — это `rejected`; сбой обмена и неожиданный статус — ошибка, а не
    security outcome.
    """
    import websockets  # noqa: PLC0415 - тестовый клиент, нужен только здесь
    import websockets.exceptions as ws_errors  # noqa: PLC0415 - только для классификации отказа

    token, cookie = await _issue_session(origin)
    try:
        async with websockets.connect(
            _SOCKET_URL,
            additional_headers={'Origin': origin, 'Cookie': cookie},
            open_timeout=_SOCKET_TIMEOUT_SEC,
        ) as socket:
            opening = await asyncio.wait_for(socket.recv(), timeout=_SOCKET_TIMEOUT_SEC)
            opening_text = opening.decode() if isinstance(opening, bytes) else opening
            if not opening_text.startswith('0'):
                raise AssertionError(f'Engine.IO не открыл сессию: {opening!r}')
            # 0.12: client token уходит в auth-payload namespace, а не в ?token=.
            await socket.send(f'40{_EVENT_NAMESPACE},{json.dumps({"token": token})}')
            await _recv_socketio(socket, f'40{_EVENT_NAMESPACE}')
            await socket.send(f'42{_EVENT_NAMESPACE},["ping"]')
            pong = await _recv_socketio(socket, f'42{_EVENT_NAMESPACE}')
            if json.loads(pong.split(',', 1)[1]) != ['ping', 'pong']:
                raise AssertionError(f'сервер не прислал pong: {pong!r}')
            return 'accepted'
    except ws_errors.InvalidStatus as exc:
        status = int(exc.response.status_code)
        if status in {400, 403}:
            return 'rejected'
        raise AssertionError(f'handshake отклонён неожиданным HTTP-статусом {status}') from exc
    except ws_errors.InvalidHandshake as exc:
        raise AssertionError(f'handshake завершился не HTTP-отказом: {type(exc).__name__}') from exc


def test_socket_handshake_rejects_foreign_origin(stack: subprocess.Popen[str]) -> None:
    """Живой Origin-барьер: чужой origin не получает события, разрешённый — получает."""
    del stack

    assert _run(_socket_handshake('https://evil.example')) == 'rejected'
    assert _run(_socket_handshake(_BASE_URL)) == 'accepted'


def test_welcome_scenario_starter_fills_draft_without_switching_agent(stack: subprocess.Popen[str]) -> None:
    """Карточка-сценарий заполняет черновик промптом и не переключает агента."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _nav(page, 'chat').click()
            page.locator('[data-action="new-chat"]').click()
            expect(page.locator('[data-mode="welcome"]')).to_be_visible()

            expect(page.locator('[data-agent-switcher]')).to_be_visible()
            expect(page.locator('[data-agent-pill]')).to_have_count(2)
            support_pill = page.locator('[data-agent-pill="support_assistant"]')
            support_pill.click()
            expect(support_pill).to_have_attribute('aria-pressed', 'true')

            starter = page.locator('[data-starter-scenario="plan"]')
            expect(starter).to_be_visible()
            starter.click()
            field = _composer(page)
            expect(field).to_have_value(
                'Помоги разобраться с задачей: собери контекст, составь план и предложи первые шаги.'
            )
            expect(support_pill).to_have_attribute('aria-pressed', 'true')
            expect(page.locator('[data-agent-pill="assistant"]')).to_have_attribute('aria-pressed', 'false')
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_sections_smoke_mobile_layout_and_shortcuts(stack: subprocess.Popen[str]) -> None:
    """Memory/MCP/Settings/Docs smoke, 390 px без overflow, Alt+3 без reload."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _assert_sections_smoke(page)
            _assert_shortcut_keeps_draft(page)
            _assert_mobile_layout(page)
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_live_run_reload_restores_stream(stack: subprocess.Popen[str]) -> None:
    """Send → `/chat/<id>` → F5 во время живого run: лента и статус продолжаются."""
    del stack
    prompt = f'slow: reload во время запуска {int(time.time())}'
    answer = f'e2e-ответ: {prompt}'

    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _assert_live_run_reload(page, prompt=prompt, answer=answer)
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_cancel_slow_run_unblocks_composer(stack: subprocess.Popen[str]) -> None:
    """Cancel медленного запуска: `cancelled`, частичного финала нет, ввод доступен."""
    del stack
    prompt = f'slow: отмена запуска {int(time.time())}'

    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _assert_cancel_slow_run(page, prompt=prompt)
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_settings_and_profile_fit_product_column(stack: subprocess.Popen[str]) -> None:
    """Настройки и профиль не обрезаются на 1024–1600: колонка ≤ продуктовой оси."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _assert_sections_fit_product_column(page)
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_failed_run_restores_status_after_reload(stack: subprocess.Popen[str]) -> None:
    """Reload упавшего запуска показывает «ошибка» и причину, а не «готов»."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _assert_terminal_status_survives_reload(
                page,
                prompt=f'fail: проверка восстановления {int(time.time())}',
                badge='ошибка',
                notice='Провайдер модели недоступен. Проверьте ключ и модель в настройках или выберите другую модель.',
            )
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_cancelled_run_restores_status_after_reload(stack: subprocess.Popen[str]) -> None:
    """Reload отменённого запуска показывает «отменён» и причину отмены."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _assert_terminal_status_survives_reload(
                page,
                prompt=f'slow: отмена перед reload {int(time.time())}',
                badge='отменён',
                notice='Запуск отменён',
                cancel=True,
            )
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_memory_disabled_state_is_honest_without_v1_flow(stack: subprocess.Popen[str]) -> None:
    """Без FILE_MEMORY_ENABLED раздел памяти показывает disabled-состояние, без v1-кандидатов."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _nav(page, 'memory').click()
            _assert_memory_headline(page)
            expect(page.locator('[data-memory-disabled="true"]')).to_be_visible()
            expect(page.get_by_text('Память выключена', exact=True)).to_be_visible()
            expect(page.locator('[data-memory-tab="files"]')).to_have_count(0)
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_hitl_approve_confirms_external_call(stack: subprocess.Popen[str]) -> None:
    """Подтверждение вызова: карточка уходит, запуск продолжен worker'ом."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _assert_hitl_decision(page, decision='approve')
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_hitl_reject_keeps_external_call_unapproved(stack: subprocess.Popen[str]) -> None:
    """Отклонение вызова: карточка уходит, запуск продолжен worker'ом."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _assert_hitl_decision(page, decision='reject')
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_review_deep_link_approves_with_honest_status(stack: subprocess.Popen[str]) -> None:
    """`/review/<id>` переживает reload, применяет решение и остаётся на экране.

    Проверяется не рендер, а durable-исход: предложение меняет статус только
    после решения, решение записывается в журнал, а экран показывает статус из
    истории и отдельный путь в разговор; повторный заход даёт то же состояние.
    """
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _nav(page, 'chat').click()
            _send_message(page, f'hitl: внешний вызов {int(time.time() * 1000)}')

            expect(page.get_by_text('Требуется подтверждение', exact=True)).to_be_visible(timeout=60_000)
            dock = page.locator('[data-approvals="true"]')
            review_link = dock.locator('[data-action="open-review"]')
            expect(review_link).to_be_visible()
            proposal_id = review_link.get_attribute('data-proposal')
            assert proposal_id, 'карточка чата не указала предложение'

            review_link.click()
            expect(page).to_have_url(f'{_BASE_URL}/review/{proposal_id}', timeout=30_000)
            review = page.locator(f'[data-review="{proposal_id}"]')
            expect(review).to_be_visible(timeout=30_000)
            expect(review.get_by_text(_HITL_ARG_VALUE, exact=False)).to_be_visible()
            expect(page.get_by_text('Область изменения', exact=True)).to_be_visible()
            # До решения предложение остаётся ожидающим.
            assert _latest_proposal()['status'] == 'pending'

            # Deep link переживает перезагрузку: адрес, а не память страницы.
            page.reload(wait_until='domcontentloaded')
            review = page.locator(f'[data-review="{proposal_id}"]')
            expect(review).to_be_visible(timeout=60_000)

            review.locator('[data-review-action="approve"]').click()
            decided = page.locator(f'[data-review-decided="{proposal_id}"]')
            expect(decided).to_be_visible(timeout=60_000)
            expect(page.get_by_text('Вызов внешнего инструмента подтверждён.', exact=False)).to_be_visible()
            expect(page.get_by_text('Решение уже принято', exact=True)).to_be_visible()
            expect(decided.get_by_text('подтверждено', exact=True)).to_be_visible()
            # Решение не уводит с проверки: уход в разговор — отдельное действие.
            expect(page).to_have_url(f'{_BASE_URL}/review/{proposal_id}')

            proposal = _latest_proposal()
            assert proposal['proposal_id'] == proposal_id, proposal
            assert proposal['status'] == 'approved', proposal
            recorded = _latest_decision()
            assert recorded['proposal_id'] == proposal_id, recorded
            assert recorded['decision'] == 'approve', recorded

            # «Открыть разговор» — ссылка, оформленная как кнопка: внутри
            # `rx.link` не бывает второй кнопки, иначе получаются два tab-stop.
            page.get_by_role('link', name='Открыть разговор', exact=True).click()
            page.wait_for_url(re.compile(rf'/chat/{re.escape(proposal["conversation_id"])}'), timeout=30_000)

            # Повторный заход по тому же адресу — тот же честный статус.
            page.goto(f'{_BASE_URL}/review/{proposal_id}', wait_until='domcontentloaded')
            expect(page.locator(f'[data-review-decided="{proposal_id}"]')).to_be_visible(timeout=60_000)
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_review_foreign_proposal_id_is_refused_without_leak(stack: subprocess.Popen[str]) -> None:
    """Чужой `proposal_id` даёт тот же отказ, что несуществующий, и БД не меняется."""
    del stack
    proposal_id, run_id = _seed_foreign_pending_proposal()
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            page.goto(f'{_BASE_URL}/review/{proposal_id}', wait_until='domcontentloaded')

            expect(page.get_by_text('Уже решено или не найдено', exact=True)).to_be_visible(timeout=60_000)
            expect(page.get_by_text(_FOREIGN_REVIEW_AFTER, exact=False)).to_have_count(0)
            expect(page.locator(f'[data-review="{proposal_id}"]')).to_have_count(0)

            assert _proposal_status_by_id(proposal_id) == 'pending'
            assert _proposal_decisions(proposal_id) == 0
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()
            _delete_foreign_proposal(proposal_id, run_id)


def test_mcp_and_settings_smoke_without_connectors(stack: subprocess.Popen[str]) -> None:
    """Подключения и настройки открываются без реального MCP; тема и профиль целы."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _assert_mcp_and_settings_smoke(page)
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_settings_language_switch_present_only_there(stack: subprocess.Popen[str]) -> None:
    """Переключатель языка есть в настройках и не дублируется на профиле и в чате."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _assert_language_switch_only_in_settings(page)
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_delete_conversation_from_history_removes_it(stack: subprocess.Popen[str]) -> None:
    """Удаление чата из истории: подтверждение, исчезновение строки, чистая лента."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _nav(page, 'chat').click()
            _send_message(page, f'удалить меня {int(time.time())}')
            # История открывается триггером; строку ищем в шторке, потому что
            # на широком экране та же строка есть в постоянной колонке.
            page.locator('[data-history-trigger]').click()
            drawer = page.locator('[data-chat-history]')
            conversation = drawer.locator('[data-conversation]').first
            expect(conversation).to_be_visible(timeout=20_000)
            conversation_id = conversation.get_attribute('data-conversation')
            assert conversation_id, 'строка истории должна нести data-conversation'

            drawer.locator(f'[data-conversation-delete="{conversation_id}"]').click()
            confirm = page.locator(f'[data-conversation-delete-confirm="{conversation_id}"]')
            expect(confirm).to_be_visible()
            confirm.click()

            expect(page.locator(f'[data-conversation="{conversation_id}"]')).to_have_count(0, timeout=20_000)
            # Открытая лента тоже очищается: удалённый чат не остаётся на экране.
            expect(page.get_by_text('Чем помочь сегодня?', exact=False)).to_be_visible(timeout=20_000)
            page.reload(wait_until='domcontentloaded')
            expect(page.locator(f'[data-conversation="{conversation_id}"]')).to_have_count(0, timeout=20_000)
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_settings_palette_switch_applies_and_survives_reload(stack: subprocess.Popen[str]) -> None:
    """Схема оформления переключается в настройках и хранится в профиле, не в браузере."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _nav(page, 'settings').click()
            graphite = page.locator('[data-palette-option="graphite"]')
            expect(graphite).to_be_visible(timeout=20_000)
            graphite.click()
            expect(page.locator('html')).to_have_attribute('data-sis-palette', 'graphite', timeout=20_000)
            # Активная схема названа текстом, а не только цветом сегмента.
            expect(page.locator('[data-palette-current="true"]')).to_have_text('Графит', timeout=20_000)
            # Не только атрибут: CSS схемы действительно применён к документу.
            accent = page.evaluate(
                "getComputedStyle(document.documentElement).getPropertyValue('--sis-accent-solid').trim().toLowerCase()"
            )
            assert accent in {'#005fb8', '#0068b8'}, accent

            # Подсказка браузера — не источник истины: после reload схема
            # приходит из профиля, даже если localStorage очищен.
            page.evaluate("localStorage.removeItem('sis-palette')")
            page.reload(wait_until='domcontentloaded')
            expect(page.locator('html')).to_have_attribute('data-sis-palette', 'graphite', timeout=20_000)
            assert not console_errors, console_errors[:5]
        finally:
            # Общий E2E-пользователь: возвращаем схему поставки, иначе следующие
            # сценарии и визуальные эталоны увидят чужую палитру.
            with contextlib.suppress(Exception):  # уборка не должна скрывать исходный сбой
                _nav(page, 'settings').click()
                coral = page.locator('[data-palette-option="coral"]')
                expect(coral).to_be_visible(timeout=10_000)
                coral.click()
                expect(page.locator('html')).to_have_attribute('data-sis-palette', 'coral', timeout=20_000)
            browser.close()


#: Акценты схемы graphite: светлый и тёмный. Первый кадр обязан быть одним из
#: них, а не кораллом схемы поставки.
_GRAPHITE_ACCENTS = frozenset({'#005fb8', '#0068b8'})

#: Признаки стенда без пререндера: dev-сервер Vite и SPA-fallback без
#: статической страницы маршрута.
_NO_PRERENDER_MARKERS = ('/@vite/client', '/@react-refresh', '__spa-fallback')


def _prerendered_html(path: str) -> str:
    """Первый HTML-ответ маршрута; без пререндера сценарий неприменим."""
    response = httpx.get(f'{_BASE_URL}{path}', timeout=30.0, follow_redirects=True)
    assert response.status_code == 200
    html = response.text
    if any(marker in html for marker in _NO_PRERENDER_MARKERS):
        pytest.skip('стенд без пререндера HTML (dev/SPA-fallback): первый кадр не проверить')
    return html


def test_auth_boot_frame_replaces_the_login_form_in_html(stack: subprocess.Popen[str]) -> None:
    """Сервер не отдаёт форму входа вошедшему: в первом ответе нейтральный кадр."""
    # Arrange
    del stack
    html = _prerendered_html('/docs')
    head = html.split('</head>', 1)[0]

    # Assert: форма входа и чужая палитра не попадают в первый кадр.
    assert 'auth-field-username' not in html
    assert 'data-boot' in html
    assert 'data-palette="' not in html
    assert 'data-nav="' not in html
    # Палитра применяется сырым тегом до монтирования React и после карты схем.
    tag = re.search(r'<script[^>]*src="/palette\.js"[^>]*>', head)
    assert tag is not None
    assert 'defer' not in tag.group(0)
    assert 'async' not in tag.group(0)
    assert head.index('__sisPalettes') < head.index('/palette.js')


def test_palette_hint_paints_the_first_frame_without_hydration(stack: subprocess.Popen[str]) -> None:
    """Подсказка схемы видна до React: коралл поставки не мелькает у пользователя."""
    # Arrange: JS-бандл не грузим, поэтому остаётся только серверный кадр.
    del stack
    _prerendered_html('/docs')
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        context = browser.new_context()
        context.route('**/assets/*.js', lambda route: route.abort())
        context.add_init_script("localStorage.setItem('sis-palette', 'graphite')")
        page = context.new_page()
        try:
            # Act
            page.goto(f'{_BASE_URL}/chat', wait_until='domcontentloaded')

            # Assert
            expect(page.locator('html')).to_have_attribute('data-sis-palette', 'graphite')
            accent = page.evaluate(
                "getComputedStyle(document.documentElement).getPropertyValue('--sis-accent-solid').trim().toLowerCase()"
            )
            assert accent in _GRAPHITE_ACCENTS, accent
            assert page.locator('#auth-field-username').count() == 0
            expect(page.locator('[data-boot="true"]')).to_have_count(1)
            # Boot-кадр без `data-palette` не записал схему поставки в подсказку.
            assert page.evaluate("localStorage.getItem('sis-palette')") == 'graphite'
        finally:
            browser.close()


def test_theme_buttons_expose_active_mode(stack: subprocess.Popen[str]) -> None:
    """После выбора темы активная кнопка помечена, а не все выглядят одинаково."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _nav(page, 'settings').click()
            dark = page.locator('[data-theme-option="dark"]')
            expect(dark).to_be_visible(timeout=20_000)
            dark.click()
            expect(dark).to_have_attribute('aria-pressed', 'true')
            expect(page.locator('[data-theme-option="light"]')).to_have_attribute('aria-pressed', 'false')

            page.goto(f'{_BASE_URL}/profile/settings', wait_until='domcontentloaded')
            profile_dark = page.locator('[data-theme-option="dark"]')
            expect(profile_dark).to_be_visible(timeout=20_000)
            expect(profile_dark).to_have_attribute('aria-pressed', 'true')
            expect(profile_dark).to_have_attribute('data-active', 'true')
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def _composer_metrics(page: Page) -> dict[str, Any]:
    """Геометрия поля ввода из браузера: высота, прокрутка и computed-стили."""
    metrics: dict[str, Any] = page.evaluate(
        r"""() => {
            const el = document.querySelector('[data-chat-input]');
            const style = getComputedStyle(el);
            const channel = (value) => {
                const part = value / 255;
                return part <= 0.03928 ? part / 12.92 : ((part + 0.055) / 1.055) ** 2.4;
            };
            const luminance = (color) => {
                const [r, g, b] = color.match(/[\d.]+/g).map(Number);
                return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
            };
            const contrast = (first, second) => {
                const [light, dark] = [luminance(first), luminance(second)].sort((left, right) => right - left);
                return (light + 0.05) / (dark + 0.05);
            };
            // Фон поля прозрачный: цвет берём у ближайшего залитого предка.
            const surface = (node) => {
                for (let current = node; current; current = current.parentElement) {
                    const background = getComputedStyle(current).backgroundColor;
                    if (background && !/^rgba?\([^)]*, ?0\)$/.test(background)) return background;
                }
                return 'rgb(255, 255, 255)';
            };
            return {
                height: el.getBoundingClientRect().height,
                scrollHeight: el.scrollHeight,
                clientHeight: el.clientHeight,
                offsetWidth: el.offsetWidth,
                clientWidth: el.clientWidth,
                overflowY: style.overflowY,
                resize: style.resize,
                placeholderContrast: contrast(
                    getComputedStyle(el, '::placeholder').color,
                    surface(el),
                ),
            };
        }"""
    )
    return metrics


def _composer_scroll_state(page: Page) -> tuple[bool, bool]:
    """Есть ли правило скроллбара в документе и листается ли поле до конца."""
    styled, scrolled = page.evaluate(
        """() => {
            const el = document.querySelector('[data-chat-input]');
            const styled = Array.from(document.querySelectorAll('style')).some((node) =>
                (node.textContent || '').includes('data-chat-input]::-webkit-scrollbar'),
            );
            el.scrollTop = el.scrollHeight;
            return [styled, el.scrollTop > 0];
        }"""
    )
    return bool(styled), bool(scrolled)


def test_composer_autogrows_to_limit_then_scrolls(stack: subprocess.Popen[str]) -> None:
    """Поле растёт само до предела строк, шестая строка включает прокрутку."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _nav(page, 'chat').click()
            field = _composer(page)
            expect(field).to_be_visible(timeout=20_000)
            expect(field).to_have_attribute('data-composer-max-rows', '5')

            empty = _composer_metrics(page)
            # Ручной resize снят: тянуть за угол больше нечего.
            assert empty['resize'] == 'none', empty
            # Подсказка берёт роль `text_placeholder`, а не Radix-серый: AA 4.5:1.
            assert empty['placeholderContrast'] >= 4.5, empty

            five = '\n'.join(f'строка {index}' for index in range(1, 6))
            _fill_composer(page, five)
            page.wait_for_function('(el) => el.clientHeight > 44', arg=field.element_handle())
            five_rows = _composer_metrics(page)
            assert five_rows['height'] > empty['height'], (empty, five_rows)
            assert five_rows['scrollHeight'] <= five_rows['clientHeight'] + 1, five_rows
            assert five_rows['overflowY'] == 'hidden', five_rows
            assert five_rows['offsetWidth'] == five_rows['clientWidth'], five_rows

            six = f'{five}\nстрока 6'
            _fill_composer(page, six)
            page.wait_for_function("() => document.querySelector('[data-chat-input]').style.overflowY === 'auto'")
            six_rows = _composer_metrics(page)
            assert six_rows['scrollHeight'] > six_rows['clientHeight'], six_rows
            # Предел — пять строк: шестая листается внутри, а не растит поле.
            assert abs(six_rows['height'] - five_rows['height']) <= 1, (five_rows, six_rows)
            # Полоса стилизована в CSS: overlay-скроллбар headless не занимает
            # место, поэтому проверяется правило и сама прокрутка, а не ширина.
            assert _composer_scroll_state(page) == (True, True)

            longer = '\n'.join(f'строка {index}' for index in range(1, 12))
            _fill_composer(page, longer)
            page.wait_for_timeout(_COMPOSER_DEBOUNCE_MS + 100)
            assert abs(_composer_metrics(page)['height'] - five_rows['height']) <= 1

            # Отправка очищает черновик: поле снова одной строкой.
            _send_message(page, 'проверка авто-роста поля')
            expect(field).to_have_value('')
            page.wait_for_function('(el) => el.getBoundingClientRect().height <= 44', arg=field.element_handle())
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def _composer_control(page: Page, selector: str) -> dict[str, float]:
    """Геометрия контрола композера из `getBoundingClientRect`.

    `bounding_box` у обёртки тултипа возвращает None, хотя кнопка видима,
    поэтому координаты читаются у самого элемента.
    """
    expect(page.locator(selector)).to_be_visible()
    box: dict[str, float] = page.locator(selector).evaluate(
        """(el) => {
            const rect = el.getBoundingClientRect();
            return {x: rect.x, y: rect.y, width: rect.width, height: rect.height};
        }"""
    )
    return {
        'x': box['x'],
        'right': box['x'] + box['width'],
        'top': box['y'],
        'bottom': box['y'] + box['height'],
        'center_y': box['y'] + box['height'] / 2,
    }


def test_composer_controls_sit_in_one_row_below_the_field(stack: subprocess.Popen[str]) -> None:
    """Скрепка, контекст, параметры и микрофон — под полем; микрофон левее отправки."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.set_viewport_size({'width': 1440, 'height': 900})
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _nav(page, 'chat').click()
            expect(page).to_have_url(f'{_BASE_URL}/chat')
            # Ряд действий проверяется в доке ленты: композер «Сегодня» живёт в
            # потоке страницы и может быть ещё не разложен в момент замера.
            expect(page.locator('[data-composer-dock]')).to_be_visible(timeout=20_000)
            field = _composer(page)
            expect(field).to_be_visible(timeout=20_000)
            page.wait_for_function(
                "() => document.querySelector('[data-chat-input]').getBoundingClientRect().height > 0"
            )

            field_box = field.bounding_box()
            controls = {
                name: _composer_control(page, selector)
                for name, selector in (
                    ('attach', '[data-composer-action="attach"]'),
                    ('context', '[data-composer-context="true"]'),
                    ('settings', '[data-composer-settings="true"]'),
                    ('mic', '[data-composer-action="mic"]'),
                    ('send', '[data-action="send"]'),
                )
            }
            # Ряд действий начинается ниже поля: поле занимает всю ширину карточки.
            assert field_box is not None
            assert min(item['top'] for item in controls.values()) >= field_box['y'] + field_box['height'] - 1, controls
            # Один ряд: центры кнопок на одной горизонтали.
            centers = [item['center_y'] for item in controls.values()]
            assert max(centers) - min(centers) <= 2, controls
            # Микрофон левее отправки, но правее параметров.
            assert controls['mic']['right'] <= controls['send']['x'] + 1
            assert controls['settings']['right'] <= controls['mic']['x'] + 1

            # На узком экране ряд не переносится: отправка остаётся крайней
            # справа, микрофон — левее неё, а подписи чипов уступают место.
            page.set_viewport_size({'width': 390, 'height': 844})
            page.wait_for_timeout(400)
            narrow = {
                name: _composer_control(page, selector)
                for name, selector in (
                    ('attach', '[data-composer-action="attach"]'),
                    ('context', '[data-composer-context="true"]'),
                    ('settings', '[data-composer-settings="true"]'),
                    ('mic', '[data-composer-action="mic"]'),
                    ('send', '[data-action="send"]'),
                )
            }
            narrow_centers = [item['center_y'] for item in narrow.values()]
            assert max(narrow_centers) - min(narrow_centers) <= 2, narrow
            assert narrow['mic']['right'] <= narrow['send']['x'] + 1, narrow
            assert narrow['send']['right'] <= 390 + 1, narrow

            # Горизонтальной прокрутки быть не должно ни у документа, ни у
            # ленты: иначе на телефоне главное действие уезжает из вида.
            overflow = page.evaluate(
                """() => {
                    const doc = document.documentElement;
                    const transcript = document.querySelector('[data-transcript="true"]');
                    return {
                        doc: [doc.scrollWidth, doc.clientWidth],
                        transcript: transcript ? [transcript.scrollWidth, transcript.clientWidth] : null,
                    };
                }"""
            )
            assert overflow['doc'][0] <= overflow['doc'][1], overflow
            if overflow['transcript'] is not None:
                assert overflow['transcript'][0] <= overflow['transcript'][1], overflow
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_chat_field_has_no_focus_ring(stack: subprocess.Popen[str]) -> None:
    """Фокус в поле не рисует рамку: границу держит карточка композера."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _nav(page, 'chat').click()
            field = _composer(page)
            expect(field).to_be_visible(timeout=20_000)
            field.click()
            # Проверяем и само поле, и Radix-обёртку: кольцо рисует именно она.
            outline = page.evaluate(
                """() => {
                    const field = document.querySelector('[data-chat-input]');
                    const root = field.closest('.rt-TextAreaRoot') || field;
                    const read = (node) => {
                        const style = getComputedStyle(node);
                        return [style.outlineStyle, style.outlineWidth, style.boxShadow];
                    };
                    return [read(field), read(root)];
                }"""
            )
            for outline_style, _outline_width, box_shadow in outline:
                # `outline-style: none` уже означает «рамки нет»: ширина по
                # умолчанию остаётся 3px и в расчёт не идёт.
                assert outline_style in {'none', ''}, outline
                assert 'rgb' not in box_shadow or 'inset' in box_shadow, outline
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_mic_action_is_enabled_and_labelled(stack: subprocess.Popen[str]) -> None:
    """Микрофон доступен и несёт подписи для браузерного скрипта."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            _nav(page, 'chat').click()
            mic = page.locator('[data-composer-action="mic"]')
            expect(mic).to_be_visible(timeout=20_000)
            expect(mic).to_have_attribute('aria-disabled', 'false')
            expect(mic).to_have_attribute('data-mic-stop-label', 'Остановить запись и распознать')
            assert page.locator('[data-mic-status="true"]').count() == 1
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_transcript_has_no_horizontal_scroll_on_mobile(stack: subprocess.Popen[str]) -> None:
    """Лента на 390 не прокручивается вбок: действия ответа не шире колонки."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            page.set_viewport_size({'width': 390, 'height': 844})
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            page.goto(f'{_BASE_URL}/chat', wait_until='domcontentloaded')
            expect(page.locator('[data-composer-card]')).to_be_visible(timeout=20_000)
            _send_message(page, 'проверка прокрутки на телефоне')
            expect(page.get_by_text('e2e-ответ:', exact=False)).to_be_visible(timeout=30_000)
            page.wait_for_timeout(400)

            widths = page.evaluate(
                """() => {
                    const doc = document.documentElement;
                    const box = document.querySelector('[data-transcript="true"]');
                    const limit = box ? box.getBoundingClientRect().right : 0;
                    const wide = box
                        ? Array.from(box.querySelectorAll('*')).filter(
                              (el) => el.getBoundingClientRect().right - limit > 1,
                          ).length
                        : 0;
                    return {
                        doc: [doc.scrollWidth, doc.clientWidth],
                        transcript: box ? [box.scrollWidth, box.clientWidth] : null,
                        wide,
                    };
                }"""
            )
            assert widths['doc'][0] <= widths['doc'][1], widths
            assert widths['transcript'] is not None, widths
            assert widths['transcript'][0] <= widths['transcript'][1], widths
            assert widths['wide'] == 0, widths
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def test_markdown_lists_table_and_code_render_with_copy(stack: subprocess.Popen[str]) -> None:
    """Markdown-ответ: видимые маркеры, шапка таблицы и копирование кода."""
    del stack
    with sync_playwright() as playwright:
        browser, context, page, console_errors = _open_page(playwright)
        try:
            # Arrange
            context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=_BASE_URL)
            page.set_viewport_size({'width': 1440, 'height': 900})
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            page.goto(f'{_BASE_URL}/chat', wait_until='domcontentloaded')
            expect(page.locator('[data-composer-card]')).to_be_visible(timeout=20_000)

            # Act
            _send_message(page, 'markdown: проверка rich-ответа')
            expect(page.get_by_text('Проверка закрывает', exact=False)).to_be_visible(timeout=30_000)
            page.wait_for_timeout(300)

            # Assert: маркеры списков, шапка таблицы и кнопка копирования кода.
            styles = page.evaluate(
                """() => {
                    const root = document.querySelector('[data-message="assistant"] [data-message-text="true"]');
                    const ul = root?.querySelector('ul');
                    const ol = root?.querySelector('ol');
                    const th = root?.querySelector('th');
                    const code = root?.querySelector('[data-code-block="true"]');
                    const copy = code?.querySelector('[data-code-copy="true"]');
                    return {
                        ul: ul ? getComputedStyle(ul).listStyleType : '',
                        ol: ol ? getComputedStyle(ol).listStyleType : '',
                        th: th ? getComputedStyle(th).backgroundColor : '',
                        code: Boolean(code),
                        copyLabel: copy ? copy.getAttribute('aria-label') : '',
                    };
                }"""
            )
            assert styles['ul'] == 'disc', styles
            assert styles['ol'] == 'decimal', styles
            assert styles['th'] not in {'', 'rgba(0, 0, 0, 0)', 'transparent'}, styles
            assert styles['code'] is True, styles
            assert styles['copyLabel'], styles

            page.locator('[data-code-copy="true"]').click()
            copied = page.evaluate('() => navigator.clipboard.readText()')
            assert 'def match_score' in copied, copied

            # На 390 rich-ответ не создаёт горизонтальный скролл ленты.
            page.set_viewport_size({'width': 390, 'height': 844})
            page.wait_for_timeout(400)
            overflow = page.evaluate(
                """() => {
                    const doc = document.documentElement;
                    const transcript = document.querySelector('[data-transcript="true"]');
                    return {
                        doc: [doc.scrollWidth, doc.clientWidth],
                        transcript: transcript ? [transcript.scrollWidth, transcript.clientWidth] : null,
                    };
                }"""
            )
            assert overflow['doc'][0] <= overflow['doc'][1], overflow
            assert overflow['transcript'] is not None, overflow
            assert overflow['transcript'][0] <= overflow['transcript'][1], overflow
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def _latest_run_conversation() -> str:
    """Идентификатор разговора последнего запуска E2E-пользователя."""
    import psycopg  # noqa: PLC0415 - синхронный клиент только для проверки в браузерном сценарии

    with psycopg.connect(_plain_dsn(), connect_timeout=3) as connection:
        row = connection.execute(
            """
            SELECT conversation_id
            FROM app.runs
            WHERE user_id = %s
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (_E2E_USER,),
        ).fetchone()
    return str(row[0]) if row else ''


def _conversation_agent_ids(conversation_id: str) -> list[str]:
    """Агенты запусков разговора в порядке создания (для проверки режима поддержки)."""
    import psycopg  # noqa: PLC0415 - синхронный клиент только для проверки в браузерном сценарии

    with psycopg.connect(_plain_dsn(), connect_timeout=3) as connection:
        rows = connection.execute(
            """
            SELECT agent_id
            FROM app.runs
            WHERE user_id = %s AND conversation_id = %s
            ORDER BY created_at ASC
            """,
            (_E2E_USER, conversation_id),
        ).fetchall()
    return [str(row[0]) for row in rows]


def test_support_widget_keeps_support_agent_across_turns(stack: subprocess.Popen[str]) -> None:
    """Плавающий виджет поддержки открывается кнопкой и удерживает агента между ходами."""
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            # Arrange: вход и круглая кнопка помощи в правом нижнем углу.
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            launcher = page.locator('[data-support-launcher]')
            expect(launcher).to_be_visible(timeout=20_000)

            # Act: открыть виджет и отправить первый ход.
            launcher.click()
            widget = page.locator('[data-support-widget]')
            expect(widget).to_be_visible()
            expect(widget.get_by_text('Помощь по продукту', exact=True)).to_be_visible()
            first = f'поддержка {int(time.time())}'
            _send_support_message(page, first)
            expect(widget.get_by_text(f'e2e-ответ: {first}', exact=False)).to_be_visible(timeout=60_000)
            conversation_id = _latest_run_conversation()
            assert len(conversation_id) == 32, conversation_id

            # Assert: первый запуск закреплён за support-агентом.
            assert _conversation_agent_ids(conversation_id) == ['support_assistant']

            # Act: второй ход в том же разговоре.
            second = f'уточнение {int(time.time())}'
            _send_support_message(page, second)
            expect(widget.get_by_text(f'e2e-ответ: {second}', exact=False)).to_be_visible(timeout=60_000)

            # Assert: агент не переключился на дефолтного.
            assert _conversation_agent_ids(conversation_id) == ['support_assistant', 'support_assistant']

            # Act + Assert: закрытие виджета возвращает кнопку, разговор сохранён.
            widget.locator('[data-support-close]').click()
            expect(widget).to_be_hidden()
            expect(launcher).to_be_visible()

            # Act + Assert: на мобильном вход живёт в drawer и открывает тот же виджет.
            page.set_viewport_size({'width': 390, 'height': 820})
            page.reload(wait_until='domcontentloaded')
            expect(launcher).to_be_hidden()
            page.locator('[data-mobile-menu]').click()
            drawer = page.locator('[data-mobile-nav]')
            expect(drawer).to_be_visible()
            drawer.locator('[data-nav="support"]').click()
            expect(drawer).to_be_hidden()
            expect(page.locator('[data-support-widget]')).to_be_visible()
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()


def _element_rect(page: Page, selector: str) -> dict[str, float]:
    """Геометрия элемента через `getBoundingClientRect` в браузере."""
    return cast(
        'dict[str, float]',
        page.locator(selector).first.evaluate(
            """el => {
              const r = el.getBoundingClientRect();
              return {top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height};
            }"""
        ),
    )


def test_support_widget_does_not_mirror_into_main_chat(stack: subprocess.Popen[str]) -> None:
    """Поддержка не открывается в центре: черновик и лента основного чата целы.

    Регрессия: виджет и центральный чат рендерили одно состояние, поэтому ввод
    в сайд-чате появлялся в основном поле, а разговор поддержки подменял
    центральную ленту.
    """
    del stack
    with sync_playwright() as playwright:
        browser, _context, page, console_errors = _open_page(playwright)
        try:
            # Arrange: основной чат и черновик основного разговора.
            page.goto(_BASE_URL, wait_until='domcontentloaded')
            _login(page)
            page.goto(f'{_BASE_URL}/chat', wait_until='domcontentloaded')
            center_field = page.locator('[data-chat-panel] [data-chat-input]')
            expect(center_field).to_be_visible(timeout=20_000)
            draft = f'черновик основного чата {int(time.time())}'
            _fill_composer(page, draft)

            # Act: открыть поддержку круглой кнопкой из раздела «Чат».
            page.locator('[data-support-launcher]').click()
            widget = page.locator('[data-support-widget]')
            expect(widget).to_be_visible()
            # Лаунчер при открытии исчезает: фокус переходит в виджет.
            expect(widget.locator('[data-support-close]')).to_be_focused()
            widget_field = widget.locator('[data-chat-input]')

            # Assert: у виджета свой пустой черновик, центральный ввод сохранён.
            expect(widget_field).to_have_value('')
            expect(center_field).to_have_value(draft)

            # Assert: компактный ряд действий помещается в 420 px — отправка не срезана.
            widget_rect = _element_rect(page, '[data-support-widget]')
            send_rect = _element_rect(page, '[data-support-widget] [data-action="send"]')
            assert send_rect['right'] <= widget_rect['right'] + 0.5, (send_rect, widget_rect)

            # Act: отправить ход из виджета.
            support_text = f'поддержка {int(time.time())}'
            _send_support_message(page, support_text)
            expect(widget.get_by_text(f'e2e-ответ: {support_text}', exact=False)).to_be_visible(timeout=60_000)

            # Assert: ответ поддержки не появился в центральной ленте, черновик цел.
            expect(center_field).to_have_value(draft)
            expect(page.locator('[data-chat-panel]').get_by_text(support_text, exact=False)).to_have_count(0)

            # Act + Assert: закрытие возвращает лаунчер, основной чат не тронут.
            widget.locator('[data-support-close]').click()
            expect(widget).to_be_hidden()
            expect(page.locator('[data-support-launcher]')).to_be_visible()
            # Фокус возвращается на вход, а не теряется в начале документа.
            expect(page.locator('[data-support-launcher]')).to_be_focused()
            expect(center_field).to_have_value(draft)

            # Act + Assert: шторка инспектора не пересекает шапку и поле ввода.
            page.set_viewport_size({'width': 1100, 'height': 820})
            page.goto(f'{_BASE_URL}/chat', wait_until='domcontentloaded')
            expect(page.locator('[data-composer-card]')).to_be_visible(timeout=20_000)
            page.locator('[data-inspector-trigger]').click()
            content = page.locator('[data-inspector-content]')
            expect(content).to_be_visible()
            # Шторка въезжает анимацией: замер после её завершения.
            page.wait_for_timeout(400)
            header = _element_rect(page, '[data-header]')
            drawer = _element_rect(page, '[data-inspector-content]')
            composer = _element_rect(page, '[data-composer-card][data-composer-dock]')
            assert drawer['top'] >= header['bottom'] - 0.5, (drawer, header)
            assert drawer['bottom'] <= composer['top'] - 0.5, (drawer, composer)
            assert not console_errors, console_errors[:5]
        finally:
            browser.close()
