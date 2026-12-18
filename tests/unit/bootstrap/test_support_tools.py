"""Support-инструменты, спека и политика required_tools."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from src.agent_core.registry.specs import SUPPORT_ASSISTANT_SPEC
from src.application.support.constants import SUPPORT_AGENT_ID
from src.application.support.diagnostics import RunDiagnostics
from src.bootstrap.factories.mcp import with_required_tools
from src.bootstrap.tools.support_tools import SupportToolset, build_support_tools
from src.bootstrap.tools.tool_bundles import BUNDLES

_CONFIG: Any = {'configurable': {'user_id': 'usr_a', 'run_id': 'run-support'}}


class _Diagnostics:
    """Фейковый сервис диагностики с предсказуемым ответом."""

    def __init__(self, summary: RunDiagnostics | None) -> None:
        self._summary = summary
        self.calls: list[dict[str, str]] = []

    async def for_user(self, *, user_id: str, run_id: str = '', current_run_id: str = '') -> RunDiagnostics | None:
        self.calls.append({'user_id': user_id, 'run_id': run_id, 'current_run_id': current_run_id})
        return self._summary


def _summary(**overrides: Any) -> RunDiagnostics:
    values: dict[str, Any] = {
        'run_id': 'run-a',
        'status': 'failed',
        'agent_id': 'assistant',
        'error_code': 'provider_unavailable',
        'error_message': 'owner@example.com',
    }
    values.update(overrides)
    return RunDiagnostics(**values)


def _toolset(diagnostics: _Diagnostics, *, docs: Any = None) -> SupportToolset:
    """Собрать toolset с фейковым сервисом без номинального наследования."""
    return SupportToolset(diagnostics=cast('Any', diagnostics), docs=docs)


class _DocsSearch:
    """Фейковый каталог справки с предсказуемой выдачей."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def search_documents(self, query: str, limit: int = 5) -> list[dict[str, str]]:
        self.calls.append((query, limit))
        return [{'path': '13-troubleshooting.md', 'title': 'Ошибки', 'group': '', 'snippet': f'…{query}…'}]


def test_support_spec_is_read_only_and_isolated() -> None:
    """Support не получает запись, MCP, память или ФС."""
    capabilities = SUPPORT_ASSISTANT_SPEC.capabilities

    assert SUPPORT_ASSISTANT_SPEC.name == SUPPORT_AGENT_ID
    assert capabilities.interrupt_on == {}
    assert capabilities.allow_user_mcp is False
    assert capabilities.filesystem_mode == 'none'
    assert capabilities.memory == ()
    assert capabilities.skills == ()
    assert capabilities.required_tools == ('search_product_docs', 'get_run_diagnostics')


def test_required_tools_union_keeps_spec_and_only_bundled_global() -> None:
    """`with_required_tools` не теряет свои required и не вливает чужие имена."""
    tools = tuple(SimpleNamespace(name=name) for name in BUNDLES[SUPPORT_AGENT_ID])
    spec = with_required_tools(SUPPORT_ASSISTANT_SPEC.model_copy(update={'tools': tools}))

    assert spec.capabilities.required_tools == SUPPORT_ASSISTANT_SPEC.capabilities.required_tools
    assert 'search_memory' not in spec.capabilities.required_tools


def test_build_support_tools_exposes_only_read_tools() -> None:
    """Без внешнего публикатора набор — ровно справка и диагностика."""
    tools = build_support_tools(diagnostics=cast('Any', _Diagnostics(_summary())))

    assert [tool.name for tool in tools] == ['search_product_docs', 'get_run_diagnostics']


def test_build_support_tools_adds_issue_when_configured() -> None:
    """С настроенным публикатором появляется третий, gated-инструмент."""
    tools = build_support_tools(
        diagnostics=cast('Any', _Diagnostics(_summary())),
        proposals=cast('Any', object()),
        journal=cast('Any', object()),
        publisher=cast('Any', object()),
        labels=('support',),
    )

    assert [tool.name for tool in tools] == [
        'search_product_docs',
        'get_run_diagnostics',
        'propose_support_issue',
    ]


async def test_docs_search_requires_authenticated_user(monkeypatch: Any) -> None:
    """Без principal поиск не выполняется."""
    toolset = _toolset(_Diagnostics(_summary()))

    result = await toolset.search_product_docs({}, 'ошибка')

    assert result['status'] == 'denied'
    assert result['error_code'] == 'unauthenticated'


async def test_docs_search_returns_ranked_snippets() -> None:
    """Поиск отдаёт пути и сниппеты, не раскрывая файловую систему."""
    docs = _DocsSearch()
    toolset = _toolset(_Diagnostics(_summary()), docs=docs)

    result = await toolset.search_product_docs(_CONFIG, 'degraded', limit=3)

    assert result['status'] == 'ok'
    assert result['data']['results'][0]['path'] == '13-troubleshooting.md'
    assert docs.calls == [('degraded', 3)]


async def test_run_diagnostics_rejects_current_support_run() -> None:
    """Диагностировать текущий support-run бессмысленно, и это отдельный отказ."""
    toolset = _toolset(_Diagnostics(_summary()))

    result = await toolset.get_run_diagnostics(_CONFIG, run_id='run-support')

    assert result['status'] == 'error'
    assert result['error_code'] == 'invalid_argument'


async def test_run_diagnostics_reports_not_found_for_foreign_run() -> None:
    """Сервис вернул `None` — модель видит `not_found`, существование не раскрыто."""
    toolset = _toolset(_Diagnostics(None))

    result = await toolset.get_run_diagnostics(_CONFIG, run_id='run-foreign')

    assert result['status'] == 'unavailable'
    assert result['error_code'] == 'not_found'


async def test_run_diagnostics_masks_pii_and_keeps_provenance() -> None:
    """Результат проходит маскирование: email не уходит модели."""
    diagnostics = _Diagnostics(_summary())
    toolset = _toolset(diagnostics)

    result = await toolset.get_run_diagnostics(_CONFIG)

    assert result['status'] == 'ok'
    assert result['provenance']['run_id'] == 'run-a'
    assert 'owner@example.com' not in str(result)
    assert diagnostics.calls == [{'user_id': 'usr_a', 'run_id': '', 'current_run_id': 'run-support'}]
