"""Переиспользование Chromium в браузерном рендере публичных страниц."""

from __future__ import annotations

import asyncio
import sys
import threading
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from src.application.errors import SourceUnavailableError
from src.infrastructure.http import rendered_web
from src.infrastructure.http.rendered_web import PlaywrightPublicWeb
from src.infrastructure.http.url_guard import UrlGuard
from src.infrastructure.runtime import run_compatible

if TYPE_CHECKING:
    from collections.abc import Iterator


@pytest.fixture(autouse=True)
def _isolated_browser(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Общий Chromium процесса не переживает тест."""
    monkeypatch.setattr(rendered_web, '_shared', None)

    async def _noop_ensure(self: object, url: str) -> None:
        del self, url

    monkeypatch.setattr(UrlGuard, 'ensure_public_host', _noop_ensure)
    yield
    if rendered_web._browser_runtime is not None:
        asyncio.run(rendered_web._shutdown_browser_runtime())


class _FakePage:
    """Страница с флагом закрытия и управляемым сбоем навигации."""

    def __init__(self, browser: _FakeBrowser) -> None:
        self._browser = browser
        self.url = 'https://example.com/job'
        self.closed = False
        self.status = 200

    async def goto(self, url: str, *, wait_until: str, timeout: int) -> SimpleNamespace:  # noqa: ASYNC109
        """Симулировать навигацию; при сбое браузер теряет соединение."""
        del url, wait_until, timeout
        if self._browser.fail_goto:
            self._browser.connected = False
            raise ConnectionResetError('browser connection lost')
        return SimpleNamespace(status=self.status)

    async def wait_for_load_state(self, state: str, *, timeout: int) -> None:  # noqa: ASYNC109
        """Считать страницу устоявшейся."""
        del state, timeout

    async def inner_text(self, selector: str) -> str:
        """Отдать текст страницы."""
        del selector
        return 'Rendered requirements'

    async def title(self) -> str:
        """Заголовок страницы."""
        return 'Job'

    async def close(self) -> None:
        """Закрыть страницу."""
        self.closed = True


class _FakeContext:
    """Одноразовый контекст с маршрутами HTTP и WebSocket."""

    def __init__(self, browser: _FakeBrowser) -> None:
        self._browser = browser
        self.page = _FakePage(browser)
        self.route_calls: list[tuple[str, Any]] = []
        self.websocket_calls: list[tuple[str, Any]] = []
        self.closed = False

    async def route(self, pattern: str, handler: Any) -> None:
        """Запомнить HTTP-обработчик."""
        self.route_calls.append((pattern, handler))

    async def route_web_socket(self, pattern: str, handler: Any) -> None:
        """Запомнить WebSocket-обработчик."""
        self.websocket_calls.append((pattern, handler))

    async def new_page(self) -> _FakePage:
        """Выдать страницу контекста."""
        return self.page

    async def close(self) -> None:
        """Закрыть контекст."""
        self.closed = True


class _FakeBrowser:
    """Браузер с отслеживанием контекстов и соединения."""

    def __init__(self, *, fail_goto: bool = False) -> None:
        self.connected = True
        self.closed = False
        self.fail_goto = fail_goto
        self.contexts: list[_FakeContext] = []

    def is_connected(self) -> bool:
        """Сообщить живое состояние соединения."""
        return self.connected

    async def new_context(self, *, java_script_enabled: bool) -> _FakeContext:
        """Создать контекст; несоединённый браузер отказывает."""
        del java_script_enabled
        if not self.connected:
            raise RuntimeError('Target page, context or browser has been closed')
        context = _FakeContext(self)
        self.contexts.append(context)
        return context

    async def close(self) -> None:
        """Закрыть браузер."""
        self.closed = True
        self.connected = False


class _FakeChromium:
    """Ответы `launch` по очереди: браузер или исключение."""

    def __init__(self, answers: list[_FakeBrowser | BaseException]) -> None:
        self.answers: list[_FakeBrowser | BaseException] = list(answers)
        self.launch_calls = 0
        self.launch_loops: list[asyncio.AbstractEventLoop] = []

    async def launch(self, **_kwargs: object) -> _FakeBrowser:
        """Вернуть следующий запланированный ответ."""
        self.launch_calls += 1
        self.launch_loops.append(asyncio.get_running_loop())
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


class _FakePlaywrightManager:
    """Асинхронный контекст `async_playwright()` с учётом выходов."""

    def __init__(self, chromium: _FakeChromium) -> None:
        self._chromium = chromium
        self.enters = 0
        self.exits = 0

    async def __aenter__(self) -> SimpleNamespace:
        """Вернуть Playwright с поддельным chromium."""
        self.enters += 1
        return SimpleNamespace(chromium=self._chromium)

    async def __aexit__(self, *args: object) -> None:
        """Запомнить закрытие соединения."""
        del args
        self.exits += 1


def _install_playwright(monkeypatch: pytest.MonkeyPatch, chromium: _FakeChromium) -> _FakePlaywrightManager:
    manager = _FakePlaywrightManager(chromium)
    monkeypatch.setattr(rendered_web, '_load_playwright', lambda: lambda: manager)
    return manager


async def test_sequential_fetches_reuse_browser_with_fresh_contexts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Второй fetch не запускает новый Chromium, но получает свой контекст и маршруты."""
    # Arrange
    browser = _FakeBrowser()
    chromium = _FakeChromium([browser])
    manager = _install_playwright(monkeypatch, chromium)
    web = PlaywrightPublicWeb()

    # Act
    first = await web.fetch('https://example.com/one')
    second = await web.fetch('https://example.com/two')
    await web.aclose()

    # Assert
    assert first.text == second.text == 'Rendered requirements'
    assert chromium.launch_calls == 1
    assert manager.enters == 1
    assert len(browser.contexts) == 2
    assert all(context.closed for context in browser.contexts)
    assert all(context.page.closed for context in browser.contexts)
    assert all(len(context.route_calls) == 1 for context in browser.contexts)
    assert all(len(context.websocket_calls) == 1 for context in browser.contexts)
    assert browser.closed is True
    assert manager.exits == 1


async def test_lost_connection_relaunches_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """Потеря соединения закрывает старый браузер и поднимает новый."""
    # Arrange
    first_browser = _FakeBrowser()
    second_browser = _FakeBrowser()
    chromium = _FakeChromium([first_browser, second_browser])
    _install_playwright(monkeypatch, chromium)
    web = PlaywrightPublicWeb()
    await web.fetch('https://example.com/job')
    first_browser.connected = False

    # Act
    document = await web.fetch('https://example.com/job')

    # Assert
    assert document.text == 'Rendered requirements'
    assert chromium.launch_calls == 2
    assert first_browser.closed is True
    assert len(second_browser.contexts) == 1


async def test_launch_failure_resets_state_and_next_fetch_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Неудачный запуск Chromium не оставляет мёртвый драйвер следующему вызову."""
    # Arrange
    browser = _FakeBrowser()
    chromium = _FakeChromium([RuntimeError('no chromium'), browser])
    manager = _install_playwright(monkeypatch, chromium)
    web = PlaywrightPublicWeb()

    # Act
    with pytest.raises(SourceUnavailableError):
        await web.fetch('https://example.com/job')
    document = await web.fetch('https://example.com/job')

    # Assert
    assert document.text == 'Rendered requirements'
    assert chromium.launch_calls == 2
    assert manager.enters == 2
    assert manager.exits == 1
    assert rendered_web._shared is not None
    assert rendered_web._shared.browser is browser


async def test_navigation_failure_discards_dead_browser_and_closes_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """Обрыв соединения во время навигации закрывает контекст и сбрасывает браузер."""
    # Arrange
    dead = _FakeBrowser(fail_goto=True)
    alive = _FakeBrowser()
    chromium = _FakeChromium([dead, alive])
    _install_playwright(monkeypatch, chromium)
    web = PlaywrightPublicWeb()

    # Act
    with pytest.raises(ConnectionResetError):
        await web.fetch('https://example.com/job')
    document = await web.fetch('https://example.com/job')

    # Assert
    assert document.text == 'Rendered requirements'
    assert dead.contexts[0].closed is True
    assert dead.contexts[0].page.closed is True
    assert dead.closed is True
    assert chromium.launch_calls == 2
    assert len(alive.contexts) == 1


def test_fetch_under_compatible_selector_runner_uses_separate_browser_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Playwright уходит в отдельный browser loop, а не в SelectorLoop worker'а."""
    # Arrange
    browser = _FakeBrowser()
    chromium = _FakeChromium([browser])
    manager = _install_playwright(monkeypatch, chromium)
    observed: dict[str, Any] = {}

    async def _scenario() -> str:
        caller_loop = asyncio.get_running_loop()
        web = PlaywrightPublicWeb()
        document = await web.fetch('https://example.com/job')
        shared = rendered_web._shared
        observed['caller_loop'] = caller_loop
        observed['browser_loop'] = shared.loop if shared is not None else None
        observed['shared_browser'] = shared.browser if shared is not None else None
        await web.aclose()
        return document.text

    # Act
    text = run_compatible(_scenario())

    # Assert
    assert text == 'Rendered requirements'
    assert chromium.launch_calls == 1
    assert len(chromium.launch_loops) == 1
    caller_loop = observed['caller_loop']
    browser_loop = observed['browser_loop']
    assert browser_loop is not None
    assert browser_loop is not caller_loop
    assert chromium.launch_loops[0] is browser_loop
    if sys.platform == 'win32':
        assert isinstance(browser_loop, asyncio.ProactorEventLoop)
        assert not isinstance(caller_loop, asyncio.ProactorEventLoop)
    assert observed['shared_browser'] is browser
    assert browser.closed is True
    assert browser_loop.is_closed() is True
    assert manager.exits == 1
    assert rendered_web._shared is None


async def test_aclose_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторный `aclose()` не падает и не оставляет поток browser loop."""
    # Arrange
    browser = _FakeBrowser()
    chromium = _FakeChromium([browser])
    _install_playwright(monkeypatch, chromium)
    web = PlaywrightPublicWeb()
    await web.fetch('https://example.com/job')

    # Act
    await web.aclose()
    await web.aclose()

    # Assert
    assert browser.closed is True
    assert rendered_web._browser_runtime is None


async def test_cancelled_fetch_does_not_leak_browser_task(monkeypatch: pytest.MonkeyPatch) -> None:
    """Отмена вызова отменяет задачу browser loop и не мешает последующему `aclose()`."""
    # Arrange
    started = threading.Event()

    class _SlowBrowser(_FakeBrowser):
        async def new_context(self, *, java_script_enabled: bool) -> _FakeContext:
            started.set()
            await asyncio.sleep(30)
            return await super().new_context(java_script_enabled=java_script_enabled)

    browser = _SlowBrowser()
    chromium = _FakeChromium([browser])
    manager = _install_playwright(monkeypatch, chromium)
    web = PlaywrightPublicWeb()
    task = asyncio.create_task(web.fetch('https://example.com/job'))
    assert await asyncio.to_thread(started.wait, 2.0)

    # Act
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2.0)
    await web.aclose()

    # Assert
    assert browser.closed is True
    assert manager.exits == 1
    assert rendered_web._browser_runtime is None
