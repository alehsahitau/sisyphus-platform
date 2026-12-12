"""Снимок экрана стенда через Python Playwright.

Нужен, когда скриншот не проходит через MCP-клиент: снимок делает сам
инструмент и отдаёт путь к файлу. Стенд локальный, поэтому по умолчанию
разрешены только loopback-адреса: удалённая страница — отдельное решение
(`SISYPHUS_DEVTOOLS_ALLOW_REMOTE_UI=1`), как и для БД.

Артефакт пишется в `logs/devtools/screenshots/` (gitignored). Там может быть
PII из реальных данных: файл не публикуется и не коммитится.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from sisyphus_devtools.environment import repo_root
from sisyphus_devtools.report import Result

__all__ = ['CaptureRequest', 'capture', 'parse_viewport', 'resolve_output']

_LOCAL_HOSTS = frozenset({'localhost', '127.0.0.1', '::1'})
_DEFAULT_VIEWPORT = (1280, 720)
_DEFAULT_TIMEOUT_MS = 30_000


class RendererMissingError(Exception):
    """Playwright или браузер не установлены."""


class BrowserUnavailableError(Exception):
    """Браузер не запустился: нет исполняемого файла или прав."""


@dataclass(frozen=True)
class CaptureRequest:
    """Параметры одного снимка."""

    url: str
    out: Path
    viewport: tuple[int, int] = _DEFAULT_VIEWPORT
    full_page: bool = False
    timeout_ms: int = _DEFAULT_TIMEOUT_MS
    wait_selector: str | None = None


def parse_viewport(raw: str) -> tuple[int, int]:
    """Разобрать `ШxВ` в размеры viewport.

    Raises:
        ValueError: Формат не `ШИРИНАxВЫСОТА` или значение не положительное.
    """
    parts = raw.strip().lower().replace('х', 'x').split('x')
    if len(parts) != 2:
        raise ValueError(f'Viewport {raw!r}: ожидается ШИРИНАxВЫСОТА, например 1280x720.')
    try:
        width, height = (int(part) for part in parts)
    except ValueError as exc:
        raise ValueError(f'Viewport {raw!r}: ширина и высота должны быть целыми.') from exc
    if width <= 0 or height <= 0:
        raise ValueError(f'Viewport {raw!r}: размеры должны быть положительными.')
    return width, height


def resolve_output(out: Path | None) -> Path:
    """Куда писать снимок: явный путь или каталог артефактов toolkit."""
    if out is not None:
        return out if out.is_absolute() else (repo_root() / out)
    stamp = datetime.now(tz=UTC).strftime('%Y%m%dT%H%M%SZ')
    return repo_root() / 'logs' / 'devtools' / 'screenshots' / f'{stamp}.png'


def _check_url(url: str) -> str:
    """Разрешить только локальный стенд, если удалённый явно не разрешён.

    Raises:
        ValueError: Схема не http/https или хост не локальный.
    """
    parts = urlsplit(url)
    if parts.scheme not in {'http', 'https'}:
        raise ValueError('Снимать можно только http/https URL.')
    host = (parts.hostname or '').lower()
    if not host:
        raise ValueError('URL без хоста.')
    if host in _LOCAL_HOSTS or os.getenv('SISYPHUS_DEVTOOLS_ALLOW_REMOTE_UI') == '1':
        return url
    raise ValueError('Удалённая страница запрещена: разрешён локальный стенд.')


def _playwright_capture(request: CaptureRequest) -> None:
    """Снять страницу Python-Playwright'ом и записать PNG.

    Raises:
        RendererMissing: Пакет playwright не установлен.
        BrowserUnavailable: Браузер не найден или не запустился.
    """
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - зависит от окружения
        raise RendererMissingError('playwright не установлен') from exc

    from sisyphus_devtools.ui_session import shared_chromium

    width, height = request.viewport
    executable = shared_chromium()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                headless=True,
                executable_path=str(executable) if executable else None,
            )
            try:
                page = browser.new_page(viewport={'width': width, 'height': height})
                page.goto(request.url, wait_until='load', timeout=request.timeout_ms)
                if request.wait_selector:
                    page.wait_for_selector(request.wait_selector, timeout=request.timeout_ms)
                request.out.parent.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(request.out), full_page=request.full_page)
            finally:
                browser.close()
    except PlaywrightError as exc:
        raise BrowserUnavailableError(str(exc)) from exc


def capture(request: CaptureRequest, *, renderer: Callable[[CaptureRequest], None] | None = None) -> Result:
    """Сделать снимок и вернуть результат с путём к файлу.

    `renderer` подменяется в тестах: браузер в unit-контуре не запускается.
    """
    try:
        url = _check_url(request.url)
    except ValueError as exc:
        return Result(operation='ui-screenshot', status='failed', reason='invalid_request', details={'error': str(exc)})
    job = CaptureRequest(
        url=url,
        out=request.out,
        viewport=request.viewport,
        full_page=request.full_page,
        timeout_ms=request.timeout_ms,
        wait_selector=request.wait_selector,
    )
    try:
        (renderer or _playwright_capture)(job)
    except RendererMissingError as exc:
        return Result(
            operation='ui-screenshot', status='blocked', reason='playwright_missing', details={'error': str(exc)}
        )
    except BrowserUnavailableError as exc:
        return Result(
            operation='ui-screenshot', status='blocked', reason='browser_unavailable', details={'error': str(exc)}
        )
    except Exception as exc:  # noqa: BLE001 - причина уходит в текст без секретов
        return Result(operation='ui-screenshot', status='failed', reason='capture_failed', details={'error': str(exc)})
    if not job.out.is_file():
        return Result(operation='ui-screenshot', status='failed', reason='file_not_written')
    return Result(
        operation='ui-screenshot',
        status='ok',
        artifacts=[str(job.out)],
        details={
            'bytes': job.out.stat().st_size,
            'viewport': f'{job.viewport[0]}x{job.viewport[1]}',
            'full_page': job.full_page,
        },
    )
