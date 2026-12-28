# ty: ignore[unknown-argument]
"""Гонки выбора документа в разделе «Документация».

Поздний ответ чтения и повторная загрузка маршрута не перетирают выбор
пользователя: второй клик по «Документация» оставляет оглавление, а in-flight
чтение старого документа не возвращает его поверх нового выбора.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

from reflex.istate.data import RouterData

from src.ui_reflex.workspace.docs_state import DocsState
from src.ui_reflex.workspace.state import WorkspaceState

if TYPE_CHECKING:
    import pytest

_DOCS: list[dict[str, str]] = [
    {'path': 'README.md', 'label': 'Справка', 'group': '', 'summary': ''},
    {'path': 'arch/01-core.md', 'label': 'Ядро', 'group': 'arch', 'summary': ''},
]
_PAGES: dict[str, tuple[str, str]] = {
    'README.md': ('Справка', 'Вводная.'),
    'arch/01-core.md': ('Ядро', 'Текст.'),
}


class _ThreadGate:
    """Управляемая задержка для одного вызова `to_thread`."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()


class _DocsService:
    """Каталог справки: синхронные чтения, как у файлового адаптера."""

    def __init__(self) -> None:
        self.load_calls = 0

    def load_documents(self) -> list[dict[str, str]]:
        self.load_calls += 1
        return [dict(entry) for entry in _DOCS]

    def read_document(self, path: str) -> tuple[str, str] | None:
        return _PAGES.get(path)


def _router(path: str) -> RouterData:
    return RouterData.from_router_data({'pathname': path, 'asPath': path, 'query': {}})


def _install_gates(
    monkeypatch: pytest.MonkeyPatch,
    gates: dict[tuple[str, ...], _ThreadGate],
) -> None:
    """Подменить `asyncio.to_thread` в секции справки управляемыми воротами."""

    async def fake_to_thread(func: Any, /, *args: Any, **kwargs: Any) -> Any:
        key = (str(getattr(func, '__name__', '')), *(str(arg) for arg in args))
        gate = gates.get(key)
        if gate is not None:
            gate.started.set()
            await gate.release.wait()
        return func(*args, **kwargs)

    monkeypatch.setattr(
        'src.ui_reflex.workspace.sections.docs.asyncio',
        SimpleNamespace(to_thread=fake_to_thread),
    )


def _wire(
    monkeypatch: pytest.MonkeyPatch,
    *,
    section: str,
    docs_selected: str = '',
) -> tuple[WorkspaceState, DocsState, _DocsService]:
    """Workspace и DocsState на общем fake-сервисе без Reflex-дерева."""
    service = _DocsService()
    docs = DocsState(_reflex_internal_init=True, init_substates=False)
    docs.locale = 'ru'
    docs.docs_selected = docs_selected
    if docs_selected:
        title, body = _PAGES[docs_selected]
        docs.docs_title = title
        docs.docs_body = body
    monkeypatch.setattr(
        'src.ui_reflex.workspace.docs_state.get_app_container',
        lambda: SimpleNamespace(user_docs_service=service),
    )
    workspace = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    workspace.section = section
    workspace.router = _router('/docs')

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is DocsState:
            return docs
        raise LookupError('нет соседнего состояния в этом тесте')

    async def _load_impl(_self: Any) -> None:
        return None

    async def _principal(_self: Any) -> str:
        return 'usr_docs'

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)
    monkeypatch.setattr(WorkspaceState, '_on_load_impl', _load_impl)
    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(WorkspaceState, '_load_section', _noop)
    monkeypatch.setattr(WorkspaceState, '_load_notifications_state', _noop)
    monkeypatch.setattr('src.ui_reflex.workspace.state.get_app_container', SimpleNamespace)
    return workspace, docs, service


async def _drain(stream: Any) -> list[Any]:
    return [event async for event in stream]


async def test_toggle_docs_during_route_refresh_keeps_table_of_contents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Второй клик по «Документация», пока идёт refresh, не открывает первую статью."""
    # Arrange: вход в справку из другого раздела, загрузка каталога под воротами.
    workspace, docs, _ = _wire(monkeypatch, section='today')
    gate = _ThreadGate()
    _install_gates(monkeypatch, {('load_documents',): gate})

    # Act: маршрут стартует, пользователь повторно нажимает «Документация».
    route = asyncio.create_task(_drain(workspace.on_load_route()))
    await asyncio.wait_for(gate.started.wait(), timeout=2)
    await workspace.toggle_docs()
    gate.release.set()
    await asyncio.wait_for(route, timeout=2)

    # Assert: раздел открыт, но выбор пользователя — оглавление.
    assert workspace.section == 'docs'
    assert [entry['path'] for entry in docs.docs] == ['README.md', 'arch/01-core.md']
    assert docs.docs_selected == ''
    assert docs.docs_title == ''
    assert docs.docs_body == ''


async def test_toggle_docs_during_auto_open_keeps_table_of_contents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Клик по «Документация» во время чтения первой статьи отменяет её показ."""
    # Arrange: каталог читается сразу, первая статья — под воротами.
    workspace, docs, _ = _wire(monkeypatch, section='today')
    gate = _ThreadGate()
    _install_gates(monkeypatch, {('read_document', 'README.md'): gate})

    # Act: маршрут начал открывать статью, пользователь вернулся к оглавлению.
    route = asyncio.create_task(_drain(workspace.on_load_route()))
    await asyncio.wait_for(gate.started.wait(), timeout=2)
    await workspace.toggle_docs()
    gate.release.set()
    await asyncio.wait_for(route, timeout=2)

    # Assert: поздний ответ чтения отброшен.
    assert docs.docs_selected == ''
    assert docs.docs_title == ''
    assert docs.docs_body == ''


async def test_repeat_route_load_keeps_open_document(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторный `on_load_route` на `/docs` не сбрасывает открытую пользователем статью."""
    # Arrange: пользователь уже в справке и читает вторую статью.
    workspace, docs, service = _wire(monkeypatch, section='docs', docs_selected='arch/01-core.md')

    # Act
    await _drain(workspace.on_load_route())

    # Assert: каталог перечитан, выбор на месте.
    assert service.load_calls == 1
    assert docs.docs_selected == 'arch/01-core.md'
    assert docs.docs_title == 'Ядро'
    assert docs.docs_body == 'Текст.'


async def test_repeat_route_load_keeps_table_of_contents(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторный `on_load_route` из оглавления не открывает первую статью сам."""
    # Arrange: пользователь уже в справке и вернулся к оглавлению.
    workspace, docs, _ = _wire(monkeypatch, section='docs')

    # Act
    await _drain(workspace.on_load_route())

    # Assert
    assert docs.docs_selected == ''


async def test_open_section_docs_first_entry_opens_first_document(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Первый переход в справку через `open_section` по-прежнему открывает первую статью."""
    # Arrange
    workspace, docs, service = _wire(monkeypatch, section='today')

    # Act
    result = await workspace.open_section('docs')

    # Assert
    assert result is None
    assert workspace.section == 'docs'
    assert service.load_calls == 1
    assert docs.docs_selected == 'README.md'
    assert docs.docs_title == 'Справка'


async def test_repeat_open_section_docs_keeps_table_of_contents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Повторный `open_section('docs')` из оглавления не открывает первую статью."""
    # Arrange: пользователь уже в справке и вернулся к оглавлению.
    workspace, docs, _ = _wire(monkeypatch, section='docs')

    # Act
    result = await workspace.open_section('docs')

    # Assert
    assert result is None
    assert workspace.section == 'docs'
    assert docs.docs_selected == ''
    assert docs.docs_title == ''
    assert docs.docs_body == ''


async def test_late_document_read_does_not_overwrite_newer_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Медленное чтение первого документа не перетирает быстро открытый второй."""
    # Arrange: оба чтения под собственными воротами.
    service = _DocsService()
    monkeypatch.setattr(
        'src.ui_reflex.workspace.docs_state.get_app_container',
        lambda: SimpleNamespace(user_docs_service=service),
    )
    gates: dict[tuple[str, ...], _ThreadGate] = {
        ('read_document', 'README.md'): _ThreadGate(),
        ('read_document', 'arch/01-core.md'): _ThreadGate(),
    }
    _install_gates(monkeypatch, gates)
    state = DocsState(_reflex_internal_init=True, init_substates=False)
    state.locale = 'ru'

    # Act: первый клик подвис, второй завершается раньше.
    first = asyncio.create_task(state.open_doc('README.md'))
    await asyncio.wait_for(gates[('read_document', 'README.md')].started.wait(), timeout=2)
    second = asyncio.create_task(state.open_doc('arch/01-core.md'))
    await asyncio.wait_for(gates[('read_document', 'arch/01-core.md')].started.wait(), timeout=2)
    gates[('read_document', 'arch/01-core.md')].release.set()
    await asyncio.wait_for(second, timeout=2)
    gates[('read_document', 'README.md')].release.set()
    await asyncio.wait_for(first, timeout=2)

    # Assert: остаётся последний выбор пользователя.
    assert state.docs_selected == 'arch/01-core.md'
    assert state.docs_title == 'Ядро'
    assert state.docs_body == 'Текст.'


async def test_close_doc_discards_in_flight_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """«К оглавлению» во время чтения не даёт документу открыться после ответа."""
    # Arrange
    service = _DocsService()
    monkeypatch.setattr(
        'src.ui_reflex.workspace.docs_state.get_app_container',
        lambda: SimpleNamespace(user_docs_service=service),
    )
    gate = _ThreadGate()
    _install_gates(monkeypatch, {('read_document', 'README.md'): gate})
    state = DocsState(_reflex_internal_init=True, init_substates=False)
    state.locale = 'ru'

    # Act
    pending = asyncio.create_task(state.open_doc('README.md'))
    await asyncio.wait_for(gate.started.wait(), timeout=2)
    await state.close_doc()
    gate.release.set()
    await asyncio.wait_for(pending, timeout=2)

    # Assert
    assert state.docs_selected == ''
    assert state.docs_body == ''
