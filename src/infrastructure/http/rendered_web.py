"""Браузерный рендер публичных страниц: недоверенный веб, который не отдаётся curl'ом.

Зачем: современные SPA-страницы рендерят содержимое на клиенте, поэтому
`HttpPublicWeb` получает пустой каркас. Здесь тот же текст снимается из уже
отрисованной страницы.

Границы:
    * тот же SSRF-гард, что у HTTP-адаптера, но проверяется **каждый** запрос
      страницы, включая субресурсы и redirect'ы;
    * отдельный контекст без cookies, без пользовательского профиля, без диска;
    * Chromium процесса переиспользуется, а контекст и маршруты одноразовые;
    * никаких кликов и ввода — только навигация и чтение;
    * текст остаётся недоверенным.
"""

from __future__ import annotations

import asyncio
import sys
import threading
from contextlib import AsyncExitStack, suppress
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Protocol
from urllib.parse import urlsplit

from src.application.errors import SourceUnavailableError
from src.application.search.dto import FetchedDocument
from src.infrastructure.http.limits import FIRST_ERROR_STATUS, MAX_TEXT_CHARS
from src.infrastructure.http.url_guard import UrlGuard, html_to_text
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine
    from concurrent.futures import Future as ConcurrentFuture

    from playwright.async_api import Route

__all__ = ['PlaywrightPublicWeb', 'RenderedPublicWeb']

_log = get_logger(__name__)

#: Сколько браузерных контекстов допускается одновременно на процесс.
_MAX_CONCURRENT_RENDERS = 2

#: Схемы, которые не выходят в сеть и не проверяются гардом.
_INERT_SCHEMES = ('data:', 'blob:', 'about:')

#: Браузер обещает только чтение: изменяющие методы не должны уходить в сеть.
_READ_ONLY_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS'})

#: Сколько ждать закрытия контекста/браузера: зависший `close` не должен
#: навсегда удерживать слот семафора.
_CLOSE_TIMEOUT_S = 5.0

#: Предел холодного запуска Chromium: зависший процесс не держит запрос вечно.
_LAUNCH_TIMEOUT_MS = 30_000

#: Имя и таймауты выделенного потока browser event loop.
_BROWSER_LOOP_NAME = 'sisyphus-playwright-loop'
_BROWSER_LOOP_START_TIMEOUT_S = 5.0
_BROWSER_LOOP_STOP_TIMEOUT_S = 5.0

_render_slots: asyncio.Semaphore | None = None


def _slots() -> asyncio.Semaphore:
    """Ленивый семафор на процесс: браузер тяжёлый, параллелить бесконечно нельзя."""
    global _render_slots  # noqa: PLW0603 - один семафор на процесс
    if _render_slots is None:
        _render_slots = asyncio.Semaphore(_MAX_CONCURRENT_RENDERS)
    return _render_slots


class _SharedBrowser:
    """Chromium процесса и Playwright-соединение, привязанные к browser loop.

    Playwright держит транспорт того loop, где стартовал: связку нельзя ни
    использовать, ни закрыть из вызывающего loop, поэтому состояние живёт на
    выделенном browser loop. Контекст и страница остаются одноразовыми:
    маршруты SSRF-гарда и WebSocket навешиваются на каждый контекст заново.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        """Подготовить пустое состояние браузера для указанного loop."""
        self.loop = loop
        self.exit_stack = AsyncExitStack()
        self.playwright: Any = None
        self.browser: Any = None
        # Запуск сериализован: два холодных вызова иначе подняли бы два
        # Chromium, и один остался бы без владельца.
        self.lock = asyncio.Lock()


class _BrowserLoopThread:
    """Выделенный поток с event loop, поддерживающим subprocess для Playwright."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._finished = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._startup_error: BaseException | None = None
        self._stopping = False

    def ensure_loop(self) -> asyncio.AbstractEventLoop:
        """Вернуть запущенный browser loop, лениво подняв поток."""
        with self._lock:
            loop = self._loop
            thread = self._thread
            if (
                loop is not None
                and thread is not None
                and thread.is_alive()
                and not loop.is_closed()
                and not self._stopping
            ):
                return loop
            self._ready.clear()
            self._finished.clear()
            self._startup_error = None
            self._loop = None
            self._stopping = False
            thread = threading.Thread(
                target=self._run,
                name=_BROWSER_LOOP_NAME,
                daemon=True,
            )
            self._thread = thread
            thread.start()
            ready = self._ready
        if not ready.wait(timeout=_BROWSER_LOOP_START_TIMEOUT_S):
            raise RuntimeError('выделенный цикл событий браузера не запустился вовремя')
        with self._lock:
            if self._startup_error is not None:
                raise RuntimeError('выделенный цикл событий браузера завершился при запуске') from self._startup_error
            if self._loop is None or self._stopping:
                raise RuntimeError('выделенный цикл событий браузера недоступен')
            return self._loop

    def _run(self) -> None:
        loop: asyncio.AbstractEventLoop | None = None
        try:
            loop = _new_browser_loop()
            with self._lock:
                self._loop = loop
            self._ready.set()
            loop.run_forever()
        except BaseException as exc:  # noqa: BLE001 - сбой потока должен быть виден вызывающему
            if loop is None:
                with self._lock:
                    self._startup_error = exc
                self._ready.set()
            else:
                _log.error(
                    'цикл событий браузера завершился с ошибкой',
                    extra={'error_type': type(exc).__name__},
                )
        finally:
            try:
                if loop is not None:
                    try:
                        _drain_browser_loop(loop)
                    except Exception as exc:  # noqa: BLE001 - остановка потока продолжается
                        _log.warning(
                            'очистка цикла событий браузера не удалась',
                            extra={'error_type': type(exc).__name__},
                        )
                    finally:
                        loop.close()
            finally:
                with self._lock:
                    if self._loop is loop:
                        self._loop = None
                        self._stopping = True
                self._finished.set()

    async def shutdown(self) -> None:
        """Закрыть Chromium/Playwright на loop, остановить и дождаться потока."""
        with self._lock:
            loop = self._loop
            thread = self._thread
            if thread is None or not thread.is_alive() or loop is None:
                self._stopping = True
                return
            already_stopping = self._stopping
            self._stopping = True
        if already_stopping:
            finished = await asyncio.to_thread(self._finished.wait, _BROWSER_LOOP_STOP_TIMEOUT_S)
            if not finished:
                _log.warning('поток цикла событий браузера не завершился вовремя')
            return
        try:
            reset_coro = _reset_browser_loop_state()
            try:
                reset = asyncio.run_coroutine_threadsafe(reset_coro, loop)
            except BaseException:
                reset_coro.close()
                raise
            await asyncio.wrap_future(reset)
        except Exception as exc:  # noqa: BLE001 - loop мог уже остановиться
            _log.warning(
                'общий Chromium не закрыт: цикл событий браузера недоступен',
                extra={'error_type': type(exc).__name__},
            )
        finally:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(loop.stop)
            if thread.is_alive():
                await asyncio.to_thread(thread.join, _BROWSER_LOOP_STOP_TIMEOUT_S)
            if thread.is_alive():
                _log.warning('поток цикла событий браузера не завершился вовремя')


class _BrowserFailure:
    """Исключение browser loop, переданное вызывающему loop без потери типа."""

    __slots__ = ('error',)

    def __init__(self, error: Exception) -> None:
        self.error = error


def _new_browser_loop() -> asyncio.AbstractEventLoop:
    """Создать loop выделенного потока с поддержкой subprocess."""
    if sys.platform == 'win32':
        proactor: Any = getattr(asyncio, 'ProactorEventLoop', None)
        if proactor is not None:
            loop: asyncio.AbstractEventLoop = proactor()
            return loop
    return asyncio.SelectorEventLoop()


def _drain_browser_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Отменить оставшиеся задачи и закрыть ресурсы browser loop перед close."""

    async def _cancel_pending() -> None:
        await asyncio.sleep(0)
        current = asyncio.current_task()
        pending = [task for task in asyncio.all_tasks() if task is not current and not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    loop.run_until_complete(asyncio.wait_for(_cancel_pending(), timeout=_BROWSER_LOOP_STOP_TIMEOUT_S))
    loop.run_until_complete(asyncio.wait_for(loop.shutdown_asyncgens(), timeout=_BROWSER_LOOP_STOP_TIMEOUT_S))
    # В typeshed 3.14 у AbstractEventLoop нет параметра timeout, хотя runtime его принимает.
    loop.run_until_complete(
        loop.shutdown_default_executor(timeout=_BROWSER_LOOP_STOP_TIMEOUT_S)  # ty: ignore[unknown-argument]
    )


async def _capture_browser_failure[T](coro: Coroutine[Any, Any, T]) -> T | _BrowserFailure:
    """Выполнить корутину browser loop, вернув ошибку значением.

    Исключение в задаче browser loop осталось бы невостребованным, если
    вызывающий отменит ожидание; передача значения снимает это предупреждение.
    """
    try:
        return await coro
    except Exception as exc:  # noqa: BLE001 - ошибка передаётся вызывающему loop
        return _BrowserFailure(exc)


async def _reset_browser_loop_state() -> None:
    global _shared, _render_slots  # noqa: PLW0603 - состояние процесса на browser loop
    try:
        await _shutdown_shared()
    finally:
        _shared = None
        _render_slots = None


#: Общий на процесс браузер: закрывается при остановке (`aclose`) или сбое,
#: а при остановке приложения завершается вместе с процессом.
_shared: _SharedBrowser | None = None

_browser_runtime: _BrowserLoopThread | None = None
_browser_runtime_lock = threading.Lock()


def _get_browser_runtime() -> _BrowserLoopThread:
    """Вернуть процессный поток browser loop, создав его при первом вызове."""
    global _browser_runtime  # noqa: PLW0603 - один поток на процесс
    with _browser_runtime_lock:
        runtime = _browser_runtime
        if runtime is None:
            runtime = _BrowserLoopThread()
            _browser_runtime = runtime
        return runtime


async def _run_on_browser_loop[T](coro: Coroutine[Any, Any, T]) -> T:
    """Выполнить корутину на выделенном browser loop, не блокируя вызывающий."""
    runtime = _get_browser_runtime()
    try:
        loop = runtime.ensure_loop()
    except BaseException:
        coro.close()
        raise
    runner = _capture_browser_failure(coro)
    try:
        concurrent_future: ConcurrentFuture[T | _BrowserFailure] = asyncio.run_coroutine_threadsafe(runner, loop)
    except BaseException:
        runner.close()
        coro.close()
        raise
    wrapped = asyncio.wrap_future(concurrent_future)
    try:
        outcome = await wrapped
    except asyncio.CancelledError:
        concurrent_future.cancel()
        raise
    if isinstance(outcome, _BrowserFailure):
        raise outcome.error
    return outcome


async def _shutdown_browser_runtime() -> None:
    """Остановить выделенный browser loop и общий Chromium (идемпотентно)."""
    global _browser_runtime  # noqa: PLW0603 - один поток на процесс
    with _browser_runtime_lock:
        runtime = _browser_runtime
    if runtime is None:
        return
    await runtime.shutdown()
    with _browser_runtime_lock:
        if _browser_runtime is runtime:
            _browser_runtime = None


async def _close_quietly(close: Awaitable[Any], *, target: str) -> None:
    """Закрыть браузерный ресурс, не позволяя зависшему `close` держать слот."""
    try:
        await asyncio.wait_for(close, timeout=_CLOSE_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - сбой закрытия не отменяет результат
        _log.warning(
            'браузерный ресурс не закрыт',
            extra={'error_type': type(exc).__name__, 'target': target},
        )


def _state() -> _SharedBrowser:
    """Вернуть состояние браузера, привязанное к текущему event loop."""
    global _shared  # noqa: PLW0603 - состояние процесса
    loop = asyncio.get_running_loop()
    if _shared is not None and _shared.loop is loop:
        return _shared
    if _shared is not None:
        _log.debug('браузерная связка из другого event loop оставлена завершению loop')
    _shared = _SharedBrowser(loop)
    return _shared


def _is_connected(browser: Any) -> bool:
    """Проверить живое соединение с Chromium; любая ошибка считается потерей."""
    try:
        return bool(browser.is_connected())
    except Exception as exc:  # noqa: BLE001 - неизвестное состояние не должно ронять рендер
        _log.warning('состояние Chromium не определено', extra={'error_type': type(exc).__name__})
        return False


async def _reset_state(state: _SharedBrowser) -> None:
    """Закрыть браузер и Playwright-соединение, чтобы следующий запуск был чистым."""
    browser = state.browser
    state.browser = None
    if browser is not None:
        await _close_quietly(browser.close(), target='browser')
    state.playwright = None
    await _close_quietly(state.exit_stack.aclose(), target='playwright')


async def _launch_browser(state: _SharedBrowser) -> Any:
    """Поднять Chromium процесса или отказать типизированной ошибкой."""
    if state.playwright is None:
        try:
            async_playwright = _load_playwright()
            state.playwright = await state.exit_stack.enter_async_context(async_playwright())
        except SourceUnavailableError:
            raise
        except Exception as exc:  # без драйвера рендер недоступен
            _log.warning(
                'Playwright не запущен для рендера',
                extra={'error_type': type(exc).__name__},
            )
            await _reset_state(state)
            raise SourceUnavailableError(
                'Браузерный рендер недоступен: установите Chromium (playwright install chromium).'
            ) from exc
    try:
        state.browser = await state.playwright.chromium.launch(
            headless=True,
            timeout=_LAUNCH_TIMEOUT_MS,
            args=['--disable-dev-shm-usage'],
        )
    except Exception as exc:  # недоступный Chromium не должен ломать сценарий
        _log.warning(
            'Chromium недоступен для рендера',
            extra={'error_type': type(exc).__name__},
        )
        # Драйвер мог умереть вместе с браузером: без сброса следующий вызов
        # повторял бы запуск на мёртвом транспорте.
        await _reset_state(state)
        raise SourceUnavailableError(
            'Браузерный рендер недоступен: установите Chromium (playwright install chromium).'
        ) from exc
    return state.browser


async def _acquire_browser() -> Any:
    """Вернуть живой Chromium процесса, заменив его после потери соединения."""
    state = _state()
    async with state.lock:
        browser = state.browser
        if browser is not None and not _is_connected(browser):
            _log.warning('Chromium потерял соединение: браузер перезапускается')
            await _reset_state(state)
            browser = None
        if browser is not None:
            return browser
        return await _launch_browser(state)


async def _discard_browser(browser: Any, *, force: bool = False) -> None:
    """Убрать общий браузер после сбоя, не трогая чужой экземпляр."""
    if not force and _is_connected(browser):
        return
    state = _state()
    async with state.lock:
        if state.browser is not browser:
            return
        _log.warning('Chromium сброшен после сбоя рендера')
        await _reset_state(state)


async def _shutdown_shared() -> None:
    """Остановить общий Chromium текущего loop (остановка приложения/тесты)."""
    global _shared  # noqa: PLW0603 - состояние процесса
    state = _shared
    if state is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _log.debug('общий Chromium не закрыт: цикл событий не запущен')
        return
    if state.loop is not loop:
        return
    async with state.lock:
        if _shared is state:
            _shared = None
        await _reset_state(state)


async def _guard_request(
    route: Route,
    guard: UrlGuard,
    *,
    request_url: str,
) -> None:
    """Проверить каждый запрос страницы и оборвать внутренние адреса.

    Разрешены только читающие методы: JavaScript недоверенной страницы не должен
    инициировать POST/PUT/DELETE, даже если агент не кликал и не вводил текст.
    """
    if request_url.startswith(_INERT_SCHEMES):
        await route.continue_()
        return
    method = str(getattr(route.request, 'method', 'GET')).upper()
    if method not in _READ_ONLY_METHODS:
        _log.warning(
            'браузерный запрос заблокирован: не read-only метод',
            extra={'method': method, 'host': urlsplit(request_url).hostname or ''},
        )
        await route.abort()
        return
    try:
        guard.validate(request_url)
        await guard.ensure_public_host(request_url)
    except SourceUnavailableError as exc:
        _log.warning(
            'браузерный запрос заблокирован гардом',
            extra={'host': urlsplit(request_url).hostname or '', 'reason': str(exc)[:120]},
        )
        await route.abort()
        return
    await route.continue_()


async def _block_websocket(web_socket: Any) -> None:
    """Закрыть WebSocket недоверенной страницы, не соединяясь с сервером.

    `context.route('**/*')` перехватывает только HTTP-запросы; без отдельного
    обработчика страница могла бы через `new WebSocket()` обойти SSRF-гард и
    read-only-ограничение. Обработчик не вызывает `connect_to_server()`, поэтому
    соединения наверх не происходит, а клиентская сторона закрывается кодом
    policy violation.
    """
    url = str(getattr(web_socket, 'url', '') or '')
    _log.warning('браузерный WebSocket заблокирован', extra={'host': urlsplit(url).hostname or ''})
    try:
        await web_socket.close(code=1008, reason='websocket blocked')
    except Exception as exc:  # noqa: BLE001 - отказ закрытия не должен пропускать соединение
        _log.warning('браузерный WebSocket: закрытие не удалось', extra={'error_type': type(exc).__name__})


class PlaywrightPublicWeb:
    """`PublicWebPort` поверх headless Chromium: навигация + чтение, без действий."""

    def __init__(
        self,
        *,
        timeout_sec: float = 20.0,
        settle_ms: int = 800,
        max_chars: int = MAX_TEXT_CHARS,
        extra_allowed_hosts: frozenset[str] = frozenset(),
    ) -> None:
        """Собрать рендерер.

        Args:
            timeout_sec: Таймаут навигации.
            settle_ms: Сколько ждать после `domcontentloaded` для догрузки данных.
            max_chars: Верхняя граница текста в ответе.
            extra_allowed_hosts: Исключения гарда; только для тестов и локальной разработки.
        """
        self._timeout_ms = int(timeout_sec * 1000)
        self._settle_ms = settle_ms
        self._max_chars = max_chars
        self._extra = extra_allowed_hosts

    async def fetch(self, url: str, *, max_chars: int = MAX_TEXT_CHARS) -> FetchedDocument:
        """Отрисовать страницу и вернуть её текст, заголовок и сигналы.

        Raises:
            SourceUnavailableError: Браузер недоступен, навигация не удалась или
                страница отдала HTTP-ошибку.
        """
        guard = UrlGuard(extra_allowed_hosts=self._extra)
        target = guard.validate(url)
        await guard.ensure_public_host(target)
        limit = min(max_chars, self._max_chars)
        return await _run_on_browser_loop(self._render_document(url=url, guard=guard, target=target, limit=limit))

    async def aclose(self) -> None:
        """Остановить выделенный browser loop и общий Chromium (идемпотентно)."""
        await _shutdown_browser_runtime()

    async def _render_document(
        self,
        *,
        url: str,
        guard: UrlGuard,
        target: str,
        limit: int,
    ) -> FetchedDocument:
        """Отрендерить документ на browser loop и собрать результат."""
        async with _slots():
            browser = await _acquire_browser()
            try:
                text, title, final_url, status = await self._render_page(browser, guard, target)
            except Exception:
                # Обрыв соединения посреди навигации не должен переиспользоваться
                # следующим запросом: мёртвый браузер закрывается и перезапускается.
                await _discard_browser(browser)
                raise

        text = text[:limit]
        _log.debug(
            'браузерный рендер завершён',
            extra={'host': urlsplit(final_url).hostname, 'status': status, 'chars': len(text)},
        )
        return FetchedDocument(
            url=url,
            final_url=final_url,
            status_code=status or 200,
            mime_type='text/html',
            text=text,
            content_hash=sha256(text.encode('utf-8')).hexdigest(),
            truncated=len(text) == limit,
            fetched_at=datetime.now(tz=UTC).isoformat(),
            metadata={
                'final_url': final_url,
                'render_engine': 'playwright',
                'title': title,
            },
        )

    async def _render_page(self, browser: Any, guard: UrlGuard, target: str) -> tuple[str, str, str, int]:
        """Отрендерить страницу в одноразовом контексте общего браузера."""
        context = await browser.new_context(java_script_enabled=True)
        route_web_socket = getattr(context, 'route_web_socket', None)
        if route_web_socket is None:
            # Fail-closed: без перехвата WebSocket страница обошла бы
            # SSRF-гард через `new WebSocket()`.
            _log.warning(
                'браузерный рендер недоступен: нет API блокировки WebSocket',
                extra={'host': urlsplit(target).hostname},
            )
            await _close_quietly(context.close(), target='context')
            await _discard_browser(browser, force=True)
            raise SourceUnavailableError('Браузерный рендер недоступен: не удалось заблокировать WebSocket.')
        page: Any = None
        try:
            await route_web_socket('**/*', _block_websocket)
            await context.route('**/*', _route_handler(guard))
            page = await context.new_page()
            response = await page.goto(target, wait_until='domcontentloaded', timeout=self._timeout_ms)
            status = int(response.status) if response is not None else 0
            if status >= FIRST_ERROR_STATUS:
                _log.warning(
                    'браузерный источник вернул ошибку',
                    extra={'host': urlsplit(target).hostname, 'status': status},
                )
                raise SourceUnavailableError(f'Источник вернул HTTP {status}.')
            await _settle(page, self._settle_ms)
            text = await _page_text(page)
            title = str(await page.title()).strip()
            final_url = str(page.url)
            return text, title, final_url, status
        finally:
            if page is not None:
                await _close_quietly(page.close(), target='page')
            await _close_quietly(context.close(), target='context')


def _route_handler(guard: UrlGuard) -> Callable[[Route], Awaitable[None]]:
    """Собрать обработчик маршрутизации с гардом."""

    async def handler(route: Route) -> None:
        await _guard_request(route, guard, request_url=route.request.url)

    return handler


def _load_playwright() -> Any:
    """Ленивый импорт: `playwright` не должен ломать импорт модуля."""
    try:
        from playwright.async_api import async_playwright  # noqa: PLC0415 - опциональная зависимость
    except ImportError as exc:  # pragma: no cover - зависит от окружения
        raise SourceUnavailableError('Браузерный рендер недоступен: пакет playwright не установлен.') from exc
    return async_playwright


async def _settle(page: Any, settle_ms: int) -> None:
    """Дождаться сетевой тишины, но не считать её обязательной."""
    try:
        await page.wait_for_load_state('networkidle', timeout=settle_ms)
    except Exception:  # noqa: BLE001 - страница может никогда не «успокоиться»
        await page.wait_for_timeout(min(settle_ms, 300))


async def _page_text(page: Any) -> str:
    """Текст отрисованной страницы: body, иначе весь HTML без тегов."""
    try:
        return str(await page.inner_text('body'))
    except Exception:  # noqa: BLE001 - у страницы может не быть body
        return html_to_text(await page.content())


class _Fetcher(Protocol):
    """Минимальный контракт адаптера публичного чтения."""

    async def fetch(self, url: str, *, max_chars: int = ...) -> FetchedDocument:
        """Загрузить документ по URL."""
        ...


class RenderedPublicWeb:
    """HTTP-first с браузерным fallback: рендер только там, где он нужен.

    Рендер дорогой (процесс + память + секунды), поэтому сначала пробуем httpx.
    Если текста мало, страница почти наверняка клиентская — тогда включается Chromium.
    """

    def __init__(
        self,
        *,
        http: _Fetcher,
        browser: _Fetcher,
        min_text_chars: int = 600,
    ) -> None:
        """Собрать композит.

        Args:
            http: Быстрый HTTP-адаптер (`PublicWebPort`).
            browser: Браузерный адаптер (`PublicWebPort`).
            min_text_chars: Порог, ниже которого HTTP-текст считается каркасом.
        """
        self._http = http
        self._browser = browser
        self._min_text_chars = min_text_chars

    async def fetch(self, url: str, *, max_chars: int = MAX_TEXT_CHARS) -> FetchedDocument:
        """Загрузить документ, при необходимости дорисовав его браузером."""
        document = await self._http.fetch(url, max_chars=max_chars)
        if len(document.text.strip()) >= self._min_text_chars:
            return document
        try:
            rendered = await self._browser.fetch(url, max_chars=max_chars)
        except Exception as exc:  # noqa: BLE001 - fallback не должен отменять чтение
            _log.info(
                'браузерный fallback не удался, остаётся HTTP-текст',
                extra={'error_type': type(exc).__name__, 'host': urlsplit(url).hostname or ''},
            )
            metadata = dict(document.metadata)
            metadata['render_fallback'] = type(exc).__name__
            return _with_metadata(document, metadata)
        if len(rendered.text.strip()) <= len(document.text.strip()):
            return document
        metadata = dict(rendered.metadata)
        metadata['http_text_chars'] = len(document.text)
        return _with_metadata(rendered, metadata)

    async def aclose(self) -> None:
        """Остановить браузерный рендерер, если он поддерживает закрытие."""
        close = getattr(self._browser, 'aclose', None)
        if close is not None:
            await close()


def _with_metadata(document: FetchedDocument, metadata: dict[str, Any]) -> FetchedDocument:
    """Вернуть копию документа с новыми метаданными."""
    return FetchedDocument(
        url=document.url,
        final_url=document.final_url,
        status_code=document.status_code,
        mime_type=document.mime_type,
        text=document.text,
        content_hash=document.content_hash,
        truncated=document.truncated,
        fetched_at=document.fetched_at,
        metadata=metadata,
    )
