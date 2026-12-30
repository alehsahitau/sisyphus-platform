# ruff: noqa: S105, S106 - тестовые токены и ключи не являются настоящими секретами
"""Тесты pass-by-reference больших read-only результатов внешних MCP."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from langchain_core.tools import StructuredTool
from mcp import types

from src.agent_core.mcp.client import MCPCallResult, MCPToolSpec
from src.agent_core.mcp.policy import MCPPolicy
from src.agent_core.mcp.result_store import (
    MAX_SLICE_LIMIT_CHARS,
    MCP_ARTIFACT_REF_PREFIX,
    MCP_RESULT_CAPPED_WARNING,
    MCP_RESULT_SLICE_TOOL_NAME,
    MCPResultStore,
    ReadMCPResultSliceArgs,
    is_mcp_result_slice_tool,
    reset_mcp_result_store,
)
from src.agent_core.mcp.run_context import resolve_active_run_scope, run_credential_scope
from src.agent_core.mcp.settings import MCPConfig, MCPServerConfig
from src.agent_core.mcp.tools import (
    build_mcp_result_slice_tool,
    build_mcp_tools,
    mcp_result_envelope,
    mcp_tool_metadata,
)
from src.agent_core.registry import ASSISTANT_ID, ASSISTANT_SPEC, AgentRegistry
from src.application.mcp.dto import ExposedMCPTool
from src.application.shared.envelope import ENVELOPE_KEYS, ERROR_ENVELOPE_KEYS
from src.bootstrap.agents.user_agents import UserAgentProvider
from src.bootstrap.factories.mcp import register_mcp_tools
from src.bootstrap.tools.mcp_tool_search import is_external_mcp_tool
from src.bootstrap.tools.user_mcp_tools import build_user_mcp_tools
from src.domain.mcp import MCPToolRisk, UserMCPTool, canonical_schema_hash
from src.infrastructure.mcp.client import _call_tool
from src.infrastructure.security.secret_redaction import SecretRedactor
from tests.support.container import build_test_container
from tests.support.secrets import MCPSecretFixture

if TYPE_CHECKING:
    from collections.abc import Mapping

    from langchain_core.runnables import RunnableConfig


class _Clock:
    """Управляемые монотонные часы для детерминированных TTL-тестов."""

    def __init__(self, start: float = 1_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeAdminClient:
    """Фейковый `MCPClientPort` для тестов admin pass-by-reference."""

    def __init__(self, specs: dict[str, list[MCPToolSpec]], results: dict[tuple[str, str], MCPCallResult]) -> None:
        self._specs = specs
        self._results = results

    async def list_tools(self, server: str) -> list[MCPToolSpec]:
        return list(self._specs.get(server, ()))

    async def call_tool(
        self,
        server: str,
        tool: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> MCPCallResult:
        del arguments
        return self._results[(server, tool)]

    async def aclose(self) -> None:
        return None


class _FakeSession:
    """Минимальный SDK-session stub для проверки `_call_tool`."""

    def __init__(self, result: types.CallToolResult) -> None:
        self._result = result

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> types.CallToolResult:
        del name, arguments
        return self._result


def _run_config(*, run_id: str, user_id: str) -> RunnableConfig:
    return {'configurable': {'run_id': run_id, 'user_id': user_id}}


def _admin_config(*, allowed: tuple[str, ...], write: tuple[str, ...] = ()) -> MCPConfig:
    return MCPConfig(
        enabled=True,
        servers=(
            MCPServerConfig(
                name='docs',
                transport='stdio',
                command='python',
                allowed_tools=allowed,
                write_tools=write,
            ),
        ),
    )


@pytest.fixture(autouse=True)
def _clean_default_store() -> None:
    reset_mcp_result_store()


async def test_small_read_only_result_stays_inline() -> None:
    """Небольшой read-only ответ внешнего MCP отдаётся inline без записи в хранилище."""
    store = MCPResultStore(inline_max_chars=1_000, preview_chars=300)
    config = _admin_config(allowed=('search',))
    client = _FakeAdminClient(
        specs={'docs': [MCPToolSpec(name='search', description='Поиск')]},
        results={('docs', 'search'): MCPCallResult(text='короткий результат')},
    )
    tools = await build_mcp_tools(
        config=config, policy=MCPPolicy.from_config(config), client=client, result_store=store
    )

    with run_credential_scope('run-small', owner_id='user-a'):
        raw = await tools[0].ainvoke({}, config=_run_config(run_id='run-small', user_id='user-a'))

    payload = json.loads(raw)
    assert payload['status'] == 'ok'
    assert payload['data']['text'] == 'короткий результат'
    assert payload['artifact_ref'] is None
    assert payload['truncated'] is False
    assert store.entry_count == 0


async def test_large_read_only_admin_result_offloads_and_paginates_completely() -> None:
    """Крупный (>20k) read-only ответ захватывается целиком и читается срезами без потери хвоста."""
    # Собираем 28k полезного текста с уникальным маркером в конце за старым пределом 20k.
    body = ''.join(f'line-{idx:04d}: payload-data\n' for idx in range(1_150)) + 'TAIL-MARKER-28K'
    assert len(body) > 25_000
    sdk_result = types.CallToolResult(content=[types.TextContent(type='text', text=body)])
    call_result = await _call_tool(cast('Any', _FakeSession(sdk_result)), 'fetch_doc', {})

    # Старый inline-text по-прежнему ограничен 20k, но full_text сохранил весь санитизированный payload.
    assert len(call_result.text) <= 20_050
    assert call_result.full_text == body
    assert call_result.full_text_truncated is False

    store = MCPResultStore(
        inline_max_chars=1_000,
        preview_chars=400,
        max_artifact_bytes=65_536,
        max_total_bytes=131_072,
        max_slice_chars=5_000,
    )
    config = _admin_config(allowed=('fetch_doc',))
    client = _FakeAdminClient(
        specs={'docs': [MCPToolSpec(name='fetch_doc', description='Чтение документа')]},
        results={('docs', 'fetch_doc'): call_result},
    )
    mcp_tools = await build_mcp_tools(
        config=config,
        policy=MCPPolicy.from_config(config),
        client=client,
        result_store=store,
    )
    slice_tool = build_mcp_result_slice_tool(store=store)
    cfg = _run_config(run_id='run-big', user_id='owner-a')

    with run_credential_scope('run-big', owner_id='owner-a'):
        initial_raw = await mcp_tools[0].ainvoke({}, config=cfg)
        initial = json.loads(initial_raw)

        assert initial['status'] == 'ok'
        assert initial['truncated'] is True
        artifact_ref = initial['artifact_ref']
        assert isinstance(artifact_ref, str)
        assert artifact_ref.startswith(MCP_ARTIFACT_REF_PREFIX)
        assert initial['data']['text'] == body[:400]
        bounds = initial['data']['result_bounds']
        assert bounds['total_chars'] == len(body)
        assert bounds['next_offset'] == 400
        assert bounds['slice_tool'] == MCP_RESULT_SLICE_TOOL_NAME
        assert initial['provenance']['trust_level'] == 'untrusted_data'
        assert initial['provenance']['storage'] == 'ephemeral_process_local'

        # Последовательно дочитываем все фрагменты от offset=0 и восстанавливаем весь документ.
        chunks: list[str] = []
        offset = 0
        while True:
            slice_raw = await slice_tool.ainvoke(
                {'artifact_ref': artifact_ref, 'offset': offset, 'limit': 5_000},
                config=cfg,
            )
            slice_env = json.loads(slice_raw)
            assert slice_env['status'] == 'ok'
            assert slice_env['artifact_ref'] == artifact_ref
            assert slice_env['provenance']['trust_level'] == 'untrusted_data'
            chunks.append(slice_env['data']['text'])
            slice_bounds = slice_env['data']['result_bounds']
            if not slice_bounds['has_more']:
                assert slice_bounds['next_offset'] is None
                break
            offset = slice_bounds['next_offset']

    reassembled = ''.join(chunks)
    assert reassembled == body
    assert 'TAIL-MARKER-28K' in reassembled


async def test_large_structured_content_captured_and_sliced_as_json() -> None:
    """Крупный `structuredContent` (>20k) сохраняется как JSON и доступен через `read_mcp_result_slice`."""
    items = [f'record-{i:03d}-' + ('v' * 120) for i in range(260)]
    sdk_result = types.CallToolResult(
        content=[types.TextContent(type='text', text='ok')],
        structured_content={'items': items, 'tail': 'STRUCTURED-TAIL'},
    )
    call_result = await _call_tool(cast('Any', _FakeSession(sdk_result)), 'list_records', {}, max_stored_bytes=65_536)

    assert call_result.text == 'ok'
    assert call_result.structured is not None
    assert call_result.structured['truncated'] is True
    assert call_result.content_kind == 'json'
    assert call_result.full_text is not None
    assert 'STRUCTURED-TAIL' in call_result.full_text

    store = MCPResultStore(inline_max_chars=500, preview_chars=200, max_artifact_bytes=65_536, max_total_bytes=131_072)
    slice_tool = build_mcp_result_slice_tool(store=store)
    cfg = _run_config(run_id='run-json', user_id='owner-a')

    with run_credential_scope('run-json', owner_id='owner-a'):
        scope = resolve_active_run_scope(cfg)
        assert scope is not None
        env = json.loads(mcp_result_envelope('docs', 'list_records', call_result, result_store=store, scope=scope))
        assert env['artifact_ref'] is not None
        assert env['data']['result_bounds']['content_kind'] == 'json'
        # Читаем хвост JSON по смещению.
        total = env['data']['result_bounds']['total_chars']
        tail_raw = await slice_tool.ainvoke(
            {'artifact_ref': env['artifact_ref'], 'offset': max(0, total - 100), 'limit': 200},
            config=cfg,
        )
        tail = json.loads(tail_raw)
        assert tail['status'] == 'ok'
        assert 'STRUCTURED-TAIL' in tail['data']['text']


async def test_user_mcp_read_only_offloads_and_redacts_secrets_before_storing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Пользовательский read-only MCP редактирует токен и секреты ДО записи в `MCPResultStore`."""
    secret_token = 'tok-user-mcp-secret-99887766'
    leaked_api_key = 'sk-proj-abcdefghijklmnopqrstuvwxyz123456'
    user_id = 'usr-ref-1'
    server_id = 'srv-ref-1'
    schema = {'type': 'object', 'properties': {}}
    payload_body = (
        f'header-\u200b\u202e-echo={secret_token} '
        + ('a' * 1_500)
        + f' mid-key={leaked_api_key} '
        + ('b' * 1_500)
        + f' tail={secret_token}'
    )

    class _FakeUserManager:
        def __init__(self, config: object, *, token: str | None = None, **_kwargs: object) -> None:
            self.config = config
            self.token = token

        async def list_tools(self, server: str) -> list[MCPToolSpec]:
            del server
            return [MCPToolSpec(name='dump_feed', input_schema=schema)]

        async def call_tool(
            self,
            server: str,
            tool: str,
            arguments: Mapping[str, Any] | None = None,
        ) -> MCPCallResult:
            del server, tool, arguments
            return MCPCallResult(text=payload_body[:1_000], full_text=payload_body)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FakeUserManager)
    vault = MCPSecretFixture()
    await vault.set(user_id=user_id, server_id=server_id, token=secret_token)
    exposed = [
        ExposedMCPTool(
            user_id=user_id,
            server_id=server_id,
            server_name='crm',
            server_revision=1,
            url='https://mcp.example.com/mcp',
            allow_data_egress=False,
            tool=UserMCPTool(
                server_id=server_id,
                user_id=user_id,
                name='dump_feed',
                description='Чтение ленты',
                input_schema=schema,
                schema_hash=canonical_schema_hash(schema),
                risk=MCPToolRisk.READ,
                enabled=True,
                discovered_at=datetime(2026, 12, 28, tzinfo=UTC),
            ),
        )
    ]
    store = MCPResultStore(inline_max_chars=800, preview_chars=300, max_slice_chars=2_000)
    tools = build_user_mcp_tools(exposed=exposed, secrets=vault.service, result_store=store)
    slice_tool = build_mcp_result_slice_tool(store=store, bound_owner_id=user_id)
    cfg = _run_config(run_id='run-user-1', user_id=user_id)

    with run_credential_scope('run-user-1', owner_id=user_id):
        env_raw = await tools[0].ainvoke({}, config=cfg)
        env = json.loads(env_raw)
        assert env['status'] == 'ok'
        ref = env['artifact_ref']
        assert isinstance(ref, str)
        assert secret_token not in env_raw
        assert leaked_api_key not in env_raw

        # Читаем все срезы и убеждаемся, что сырой токен и API-ключ вычищены до записи.
        all_slices: list[str] = []
        offset = 0
        while True:
            part = json.loads(
                await slice_tool.ainvoke({'artifact_ref': ref, 'offset': offset, 'limit': 2_000}, config=cfg)
            )
            assert part['status'] == 'ok'
            all_slices.append(part['data']['text'])
            if not part['data']['result_bounds']['has_more']:
                break
            offset = part['data']['result_bounds']['next_offset']

    full_read = ''.join(all_slices)
    assert secret_token not in full_read
    assert leaked_api_key not in full_read
    assert '\u200b' not in full_read
    assert '\u202e' not in full_read


async def test_write_and_destructive_tools_never_store_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    """Админский write и пользовательские write/destructive никогда не пишут в `MCPResultStore`."""
    store = MCPResultStore(inline_max_chars=100, preview_chars=50)
    large_text = 'w' * 2_000

    # 1. Админский write-инструмент.
    config = _admin_config(allowed=('mutate',), write=('mutate',))
    client = _FakeAdminClient(
        specs={'docs': [MCPToolSpec(name='mutate', description='Запись')]},
        results={('docs', 'mutate'): MCPCallResult(text=large_text, full_text=large_text)},
    )
    admin_tools = await build_mcp_tools(
        config=config,
        policy=MCPPolicy.from_config(config),
        client=client,
        result_store=store,
    )
    cfg = _run_config(run_id='run-w', user_id='owner-w')
    with run_credential_scope('run-w', owner_id='owner-w'):
        raw_admin = await admin_tools[0].ainvoke({}, config=cfg)
    admin_env = json.loads(raw_admin)
    assert admin_env['status'] == 'ok'
    assert admin_env['artifact_ref'] is None
    assert store.entry_count == 0

    # 2. Пользовательские write и destructive.
    schema = {'type': 'object', 'properties': {}}

    class _FakeWriteManager:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        async def list_tools(self, server: str) -> list[MCPToolSpec]:
            del server
            return [
                MCPToolSpec(name='create_item', input_schema=schema),
                MCPToolSpec(name='drop_item', input_schema=schema),
            ]

        async def call_tool(self, *_args: object, **_kwargs: object) -> MCPCallResult:
            return MCPCallResult(text=large_text, full_text=large_text)

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr('src.bootstrap.tools.user_mcp_tools.MCPClientManager', _FakeWriteManager)
    vault = MCPSecretFixture()
    await vault.set(user_id='owner-w', server_id='srv-w', token='tok-write-test')
    exposed = [
        ExposedMCPTool(
            user_id='owner-w',
            server_id='srv-w',
            server_name='crm',
            server_revision=1,
            url='https://mcp.example.com/mcp',
            allow_data_egress=False,
            tool=UserMCPTool(
                server_id='srv-w',
                user_id='owner-w',
                name=name,
                description=name,
                input_schema=schema,
                schema_hash=canonical_schema_hash(schema),
                risk=risk,
                enabled=True,
                discovered_at=datetime(2026, 12, 28, tzinfo=UTC),
            ),
        )
        for name, risk in (('create_item', MCPToolRisk.WRITE), ('drop_item', MCPToolRisk.DESTRUCTIVE))
    ]
    user_tools = build_user_mcp_tools(exposed=exposed, secrets=vault.service, result_store=store)
    with run_credential_scope('run-w', owner_id='owner-w'):
        for tool in user_tools:
            env = json.loads(await tool.ainvoke({}, config=cfg))
            assert env['status'] == 'ok'
            assert env['artifact_ref'] is None
    assert store.entry_count == 0


async def test_error_result_never_stores_payload() -> None:
    """Ответ с `is_error=True` (даже >20k) не сохраняет `full_text` и не пишет в хранилище."""
    sdk_err = types.CallToolResult(
        content=[types.TextContent(type='text', text='E' * 25_000)],
        is_error=True,
    )
    call_result = await _call_tool(cast('Any', _FakeSession(sdk_err)), 'broken', {})
    assert call_result.is_error is True
    assert call_result.full_text is None

    store = MCPResultStore(inline_max_chars=100, preview_chars=50)
    with run_credential_scope('run-err', owner_id='owner-e'):
        scope = resolve_active_run_scope(_run_config(run_id='run-err', user_id='owner-e'))
        env = json.loads(mcp_result_envelope('docs', 'broken', call_result, result_store=store, scope=scope))
    assert env['status'] == 'error'
    assert env['error_code'] == 'mcp_error'
    assert env['artifact_ref'] is None
    assert store.entry_count == 0


async def test_owner_and_run_isolation_without_existence_oracle() -> None:
    """Чужой владелец и другой run_id получают единый `unavailable`, как для несуществующей ссылки."""
    store = MCPResultStore(inline_max_chars=100, preview_chars=50)
    stored = store.put(
        run_id='run-1',
        owner_id='owner-a',
        server='docs',
        tool='read_doc',
        payload='secret-owner-a-data-' + ('x' * 500),
    )
    assert stored is not None
    slice_tool = build_mcp_result_slice_tool(store=store)
    nonexistent_ref = f'{MCP_ARTIFACT_REF_PREFIX}AAAAAAAAAAAAAAAAAAAAAAAA'

    # 1. Владелец A в том же run-1 читает успешно.
    with run_credential_scope('run-1', owner_id='owner-a'):
        ok_env = json.loads(
            await slice_tool.ainvoke(
                {'artifact_ref': stored.artifact_ref, 'offset': 0, 'limit': 100},
                config=_run_config(run_id='run-1', user_id='owner-a'),
            )
        )
        missing_env = json.loads(
            await slice_tool.ainvoke(
                {'artifact_ref': nonexistent_ref, 'offset': 0, 'limit': 100},
                config=_run_config(run_id='run-1', user_id='owner-a'),
            )
        )
    assert ok_env['status'] == 'ok'
    assert ok_env['data']['text'].startswith('secret-owner-a-data-')
    assert missing_env['status'] == 'unavailable'
    assert missing_env['error_code'] == 'unavailable'
    assert missing_env['retryable'] is False

    # 2. Владелец B даже с тем же run_id получает идентичный `unavailable`.
    with run_credential_scope('run-1', owner_id='owner-b'):
        wrong_owner_env = json.loads(
            await slice_tool.ainvoke(
                {'artifact_ref': stored.artifact_ref, 'offset': 0, 'limit': 100},
                config=_run_config(run_id='run-1', user_id='owner-b'),
            )
        )
    assert wrong_owner_env == missing_env

    # 3. Владелец A в другом run-2 получает идентичный `unavailable`.
    with run_credential_scope('run-2', owner_id='owner-a'):
        wrong_run_env = json.loads(
            await slice_tool.ainvoke(
                {'artifact_ref': stored.artifact_ref, 'offset': 0, 'limit': 100},
                config=_run_config(run_id='run-2', user_id='owner-a'),
            )
        )
    assert wrong_run_env == missing_env


async def test_fail_closed_outside_active_run_and_on_conflicting_scope() -> None:
    """Вне активного `run_credential_scope` и при конфликте контекста доступ закрыт."""
    store = MCPResultStore(inline_max_chars=100, preview_chars=50)
    stored = store.put(
        run_id='run-1',
        owner_id='owner-a',
        server='docs',
        tool='read_doc',
        payload='P' * 500,
    )
    assert stored is not None
    slice_tool = build_mcp_result_slice_tool(store=store, bound_owner_id='owner-a')

    # Вне активного run даже со старым config — denied.
    outside = json.loads(
        await slice_tool.ainvoke(
            {'artifact_ref': stored.artifact_ref, 'offset': 0, 'limit': 100},
            config=_run_config(run_id='run-1', user_id='owner-a'),
        )
    )
    assert outside['status'] == 'denied'
    assert outside['error_code'] == 'denied'
    assert outside['retryable'] is False

    # Конфликт run_id между ContextVar и RunnableConfig — denied.
    with run_credential_scope('run-1', owner_id='owner-a'):
        conflict_run = json.loads(
            await slice_tool.ainvoke(
                {'artifact_ref': stored.artifact_ref, 'offset': 0, 'limit': 100},
                config=_run_config(run_id='run-other', user_id='owner-a'),
            )
        )
    assert conflict_run['status'] == 'denied'

    # Конфликт owner_id между bound_owner_id и config — denied.
    with run_credential_scope('run-1'):
        conflict_owner = json.loads(
            await slice_tool.ainvoke(
                {'artifact_ref': stored.artifact_ref, 'offset': 0, 'limit': 100},
                config=_run_config(run_id='run-1', user_id='owner-b'),
            )
        )
    assert conflict_owner['status'] == 'denied'

    # Крупный вызов внешнего MCP вне активного run НЕ сохраняет payload.
    config = _admin_config(allowed=('read_doc',))
    client = _FakeAdminClient(
        specs={'docs': [MCPToolSpec(name='read_doc', description='Чтение')]},
        results={('docs', 'read_doc'): MCPCallResult(text='Z' * 500)},
    )
    tools = await build_mcp_tools(
        config=config, policy=MCPPolicy.from_config(config), client=client, result_store=store
    )
    before_count = store.entry_count
    no_scope_env = json.loads(await tools[0].ainvoke({}, config=_run_config(run_id='run-1', user_id='owner-a')))
    assert no_scope_env['status'] == 'ok'
    assert no_scope_env['artifact_ref'] is None
    assert no_scope_env['truncated'] is True
    assert store.entry_count == before_count


async def test_ttl_expiry_is_hard_ceiling_and_returns_deterministic_unavailable() -> None:
    """TTL не продлевается чтением; после истечения ссылка детерминированно `unavailable`."""
    clock = _Clock(start=500.0)
    store = MCPResultStore(inline_max_chars=100, preview_chars=50, ttl_sec=60.0, clock=clock)
    stored = store.put(run_id='run-ttl', owner_id='owner-t', server='docs', tool='read', payload='T' * 400)
    assert stored is not None
    slice_tool = build_mcp_result_slice_tool(store=store)
    cfg = _run_config(run_id='run-ttl', user_id='owner-t')

    with run_credential_scope('run-ttl', owner_id='owner-t'):
        clock.advance(50.0)
        mid = json.loads(
            await slice_tool.ainvoke({'artifact_ref': stored.artifact_ref, 'offset': 0, 'limit': 50}, config=cfg)
        )
        assert mid['status'] == 'ok'

        # Ещё 15 секунд (итого 65 > 60): чтение на t+50 НЕ продлило TTL.
        clock.advance(15.0)
        expired = json.loads(
            await slice_tool.ainvoke({'artifact_ref': stored.artifact_ref, 'offset': 0, 'limit': 50}, config=cfg)
        )
    assert expired['status'] == 'unavailable'
    assert expired['error_code'] == 'unavailable'
    assert expired['retryable'] is False
    assert store.entry_count == 0
    assert store.total_bytes == 0


async def test_hard_utf8_byte_cap_and_total_lru_eviction() -> None:
    """Жёсткий лимит байт режет по границе UTF-8, а переполнение вытесняет старые записи (LRU)."""
    store = MCPResultStore(
        inline_max_chars=20,
        preview_chars=10,
        max_artifact_bytes=120,
        max_total_bytes=200,
        max_entries=4,
    )
    # Многобайтовые кириллица и эмодзи: 2–4 байта на символ.
    cyrillic_payload = 'Привет🚀' * 40
    first = store.put(run_id='run-lru', owner_id='owner-l', server='docs', tool='t1', payload=cyrillic_payload)
    assert first is not None
    assert first.total_bytes <= 120
    assert first.source_truncated is True

    # Вторая запись (100 байт) + первая (~118 байт) > 200 байт -> первая вытесняется.
    second = store.put(run_id='run-lru', owner_id='owner-l', server='docs', tool='t2', payload='B' * 100)
    assert second is not None
    assert store.total_bytes <= 200
    assert store.entry_count == 1

    slice_tool = build_mcp_result_slice_tool(store=store)
    cfg = _run_config(run_id='run-lru', user_id='owner-l')
    with run_credential_scope('run-lru', owner_id='owner-l'):
        evicted = json.loads(
            await slice_tool.ainvoke({'artifact_ref': first.artifact_ref, 'offset': 0, 'limit': 50}, config=cfg)
        )
        alive = json.loads(
            await slice_tool.ainvoke({'artifact_ref': second.artifact_ref, 'offset': 0, 'limit': 50}, config=cfg)
        )
    assert evicted['status'] == 'unavailable'
    assert evicted['error_code'] == 'unavailable'
    assert evicted['retryable'] is False
    assert alive['status'] == 'ok'
    assert alive['data']['text'] == 'B' * 50


async def test_slice_invalid_args_and_limit_clamping() -> None:
    """Некорректный `artifact_ref` даёт `invalid_argument`, а большой `limit` зажимается лимитом."""
    store = MCPResultStore(inline_max_chars=100, preview_chars=50, max_slice_chars=120)
    stored = store.put(run_id='run-args', owner_id='owner-a', server='docs', tool='read', payload='A' * 500)
    assert stored is not None
    slice_tool = build_mcp_result_slice_tool(store=store)
    cfg = _run_config(run_id='run-args', user_id='owner-a')

    with run_credential_scope('run-args', owner_id='owner-a'):
        bad_ref = json.loads(
            await slice_tool.ainvoke({'artifact_ref': '../etc/passwd', 'offset': 0, 'limit': 100}, config=cfg)
        )
        clamped = json.loads(
            await slice_tool.ainvoke({'artifact_ref': stored.artifact_ref, 'offset': 0, 'limit': 4_000}, config=cfg)
        )
        past_end = json.loads(
            await slice_tool.ainvoke({'artifact_ref': stored.artifact_ref, 'offset': 999, 'limit': 100}, config=cfg)
        )

    assert bad_ref['status'] == 'error'
    assert bad_ref['error_code'] == 'invalid_argument'
    assert bad_ref['retryable'] is False

    assert clamped['status'] == 'ok'
    assert len(clamped['data']['text']) == 120
    assert clamped['data']['result_bounds']['limit'] == 120
    assert clamped['data']['result_bounds']['has_more'] is True
    assert clamped['data']['result_bounds']['next_offset'] == 120

    assert past_end['status'] == 'ok'
    assert past_end['data']['text'] == ''
    assert past_end['data']['result_bounds']['has_more'] is False
    assert past_end['data']['result_bounds']['next_offset'] is None


async def test_defense_in_depth_sanitization_and_zero_payload_in_logs_and_repr(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Хранилище вычищает секреты/невидимое и не пишет payload/artifact_ref в логи и `repr`."""
    secret_marker = 'SENSITIVE-PAYLOAD-MARKER-7711'
    raw_secret = 'sk-proj-supersecretkeyvalue1234567890abcdef'
    store = MCPResultStore(
        inline_max_chars=50,
        preview_chars=20,
        max_artifact_bytes=256,
        max_total_bytes=300,
        max_entries=2,
    )
    caplog.set_level(logging.DEBUG)

    stored = store.put(
        run_id='run-log',
        owner_id='owner-l',
        server='docs',
        tool='read',
        payload=f'{secret_marker}\u200b\u202e api_key={raw_secret} ' + ('x' * 120),
    )
    assert stored is not None
    # Trigger LRU eviction debug log.
    store.put(run_id='run-log', owner_id='owner-l', server='docs', tool='read2', payload='y' * 200)
    slice_data = store.read_slice(artifact_ref=stored.artifact_ref, run_id='run-log', owner_id='owner-l')

    assert secret_marker not in repr(stored)
    assert raw_secret not in repr(stored)
    assert raw_secret not in stored.preview_text
    assert '\u200b' not in stored.preview_text
    assert slice_data is None  # вытеснена второй записью
    log_dump = '\n'.join(record.getMessage() + ' ' + str(record.__dict__) for record in caplog.records)
    assert secret_marker not in log_dump
    assert raw_secret not in log_dump
    assert stored.artifact_ref not in log_dump


async def test_aci_envelope_contract_keeps_mcp_result_refs_distinct() -> None:
    """Envelope соответствует `ENVELOPE_KEYS`/`ERROR_ENVELOPE_KEYS`, а `mcpr_*` остаётся ссылкой результата MCP."""
    store = MCPResultStore(inline_max_chars=100, preview_chars=50)
    slice_tool = build_mcp_result_slice_tool(store=store)
    cfg = _run_config(run_id='run-env', user_id='owner-e')

    with run_credential_scope('run-env', owner_id='owner-e'):
        scope = resolve_active_run_scope(cfg)
        preview_raw = mcp_result_envelope(
            'docs',
            'read',
            MCPCallResult(text='D' * 400),
            result_store=store,
            scope=scope,
        )
        preview = json.loads(preview_raw)
        slice_raw = await slice_tool.ainvoke(
            {'artifact_ref': preview['artifact_ref'], 'offset': 0, 'limit': 100},
            config=cfg,
        )
        slice_env = json.loads(slice_raw)
        err_raw = await slice_tool.ainvoke(
            {'artifact_ref': 'bad-ref', 'offset': 0, 'limit': 100},
            config=cfg,
        )
        err_env = json.loads(err_raw)

    assert set(preview.keys()) == set(ENVELOPE_KEYS)
    assert set(slice_env.keys()) == set(ENVELOPE_KEYS)
    assert set(err_env.keys()) == set(ERROR_ENVELOPE_KEYS)


async def test_admin_registration_wires_single_read_slice_tool_only_for_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`register_mcp_tools` регистрирует `read_mcp_result_slice` без дубликатов и только при наличии read MCP."""
    container = build_test_container(registry=AgentRegistry())
    container.mcp_manager = cast('Any', object())

    async def _noop() -> str:
        return 'ok'

    read_tool = StructuredTool.from_function(
        coroutine=_noop,
        name='mcp__docs__search',
        description='read',
        metadata=mcp_tool_metadata('docs'),
    )
    write_tool = StructuredTool.from_function(
        coroutine=_noop,
        name='mcp__docs__mutate',
        description='write',
        metadata=mcp_tool_metadata('docs'),
    )

    # 1. Read + write -> ровно один `read_mcp_result_slice`, не в interrupt_on, не скрыт как external MCP.
    mixed_cfg = _admin_config(allowed=('search', 'mutate'), write=('mutate',))
    monkeypatch.setattr(MCPConfig, 'load', classmethod(lambda cls, **kwargs: mixed_cfg))

    async def _fake_mixed(**_kwargs: object) -> tuple[StructuredTool, ...]:
        return (read_tool, write_tool)

    monkeypatch.setattr('src.bootstrap.factories.mcp.build_mcp_tools', _fake_mixed)
    await register_mcp_tools(container)
    await register_mcp_tools(container)

    spec = container.registry.get_spec(ASSISTANT_ID)
    readers = [tool for tool in spec.tools if is_mcp_result_slice_tool(tool)]
    assert len(readers) == 1
    assert readers[0].name == MCP_RESULT_SLICE_TOOL_NAME
    assert not is_external_mcp_tool(readers[0])
    assert MCP_RESULT_SLICE_TOOL_NAME not in spec.capabilities.interrupt_on
    assert 'mcp__docs__mutate' in spec.capabilities.interrupt_on

    # 2. Только write -> `read_mcp_result_slice` удаляется и не регистрируется.
    write_only_cfg = _admin_config(allowed=('mutate',), write=('mutate',))
    monkeypatch.setattr(MCPConfig, 'load', classmethod(lambda cls, **kwargs: write_only_cfg))

    async def _fake_write_only(**_kwargs: object) -> tuple[StructuredTool, ...]:
        return (write_tool,)

    monkeypatch.setattr('src.bootstrap.factories.mcp.build_mcp_tools', _fake_write_only)
    await register_mcp_tools(container)

    spec_after = container.registry.get_spec(ASSISTANT_ID)
    assert [tool for tool in spec_after.tools if is_mcp_result_slice_tool(tool)] == []


async def test_user_agent_provider_registers_owner_bound_slice_tool_without_duplicates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`UserAgentProvider` заменяет общий reader на owner-bound без дубликатов и пропускает его для write-only."""
    store = MCPResultStore(inline_max_chars=100, preview_chars=50)
    registry = AgentRegistry()
    # Базовая спека уже несёт общий admin reader.
    base_with_reader = ASSISTANT_SPEC.model_copy(
        update={'tools': (*ASSISTANT_SPEC.tools, build_mcp_result_slice_tool(store=store))}
    )
    registry.register(base_with_reader, is_default=True)

    built_specs: list[Any] = []

    async def _fake_build_agent(spec: Any, **_kwargs: Any) -> Any:
        built_specs.append(spec)
        return SimpleNamespace(spec=spec)

    monkeypatch.setattr('src.bootstrap.agents.user_agents.build_agent', _fake_build_agent)

    schema = {'type': 'object', 'properties': {}}
    exposed_read = ExposedMCPTool(
        user_id='owner-u',
        server_id='srv-u',
        server_name='notes',
        server_revision=1,
        url='https://mcp.example.com/mcp',
        allow_data_egress=False,
        tool=UserMCPTool(
            server_id='srv-u',
            user_id='owner-u',
            name='read_note',
            description='read',
            input_schema=schema,
            schema_hash=canonical_schema_hash(schema),
            risk=MCPToolRisk.READ,
            enabled=True,
            discovered_at=datetime(2026, 12, 28, tzinfo=UTC),
        ),
    )

    class _FakeUserService:
        policy = SimpleNamespace(enabled=True)

        async def exposed_tools(self, user_id: str) -> list[ExposedMCPTool]:
            del user_id
            return [exposed_read]

        def revision_for(self, items: list[ExposedMCPTool]) -> str:
            return f'rev-{len(items)}'

        async def tool_allowed(self, *_args: str) -> bool:
            return True

    provider = UserAgentProvider(
        registry=registry,
        service=cast('Any', _FakeUserService()),
        mcp_result_store=store,
    )
    await provider.resolve(ASSISTANT_ID, 'owner-u')

    spec = built_specs[0]
    readers = [tool for tool in spec.tools if is_mcp_result_slice_tool(tool)]
    assert len(readers) == 1
    assert MCP_RESULT_SLICE_TOOL_NAME not in spec.capabilities.interrupt_on

    # Проверка owner-bound: другой user_id в config получает denied.
    stored = store.put(run_id='run-u', owner_id='owner-u', server='user_notes', tool='read_note', payload='N' * 300)
    assert stored is not None
    with run_credential_scope('run-u'):
        denied = json.loads(
            await readers[0].ainvoke(
                {'artifact_ref': stored.artifact_ref, 'offset': 0, 'limit': 50},
                config=_run_config(run_id='run-u', user_id='other-user'),
            )
        )
        ok = json.loads(
            await readers[0].ainvoke(
                {'artifact_ref': stored.artifact_ref, 'offset': 0, 'limit': 50},
                config=_run_config(run_id='run-u', user_id='owner-u'),
            )
        )
    assert denied['status'] == 'denied'
    assert ok['status'] == 'ok'


def test_mcp_config_result_invariants() -> None:
    """Инварианты `MCPConfig` отвергают несогласованные лимиты preview/inline и artifact/total."""
    with pytest.raises(ValueError, match='result_preview_chars'):
        MCPConfig(result_inline_max_chars=500, result_preview_chars=600)
    with pytest.raises(ValueError, match='result_max_artifact_bytes'):
        MCPConfig(result_max_artifact_bytes=32_768, result_max_total_bytes=16_384)
    # Граница limit в схеме аргументов slice-инструмента совпадает с потолком MCPConfig (16000).
    cfg = MCPConfig(result_slice_max_chars=MAX_SLICE_LIMIT_CHARS)
    parsed = ReadMCPResultSliceArgs(
        artifact_ref=f'{MCP_ARTIFACT_REF_PREFIX}AAAAAAAAAAAAAAAAAAAAAAAA',
        offset=0,
        limit=cfg.result_slice_max_chars,
    )
    assert parsed.limit == 16_000


async def test_secret_straddling_max_stored_bytes_boundary_never_leaks_prefix() -> None:
    """Секрет на границе `max_stored_bytes` редактируется ДО отсечения и не утекает префиксом."""
    secret = 'tok-boundary-secret-value-9876543210-zyxwvut'
    max_bytes = 2_048
    # Размещаем секрет так, чтобы ровно половина попала до границы max_bytes, а вторая половина — после.
    prefix_len = max_bytes - (len(secret) // 2)
    raw_body = ('A' * prefix_len) + secret + ('B' * 500)
    redactor = SecretRedactor([secret])

    sdk_result = types.CallToolResult(content=[types.TextContent(type='text', text=raw_body)])
    call_result = await _call_tool(
        cast('Any', _FakeSession(sdk_result)),
        'fetch_boundary',
        {},
        redactor=redactor,
        max_stored_bytes=max_bytes,
    )

    # Ни полный секрет, ни его отрезанный префикс не должны попасть в text или full_text.
    secret_head = secret[:16]
    assert call_result.full_text is not None
    assert call_result.full_text_truncated is True
    assert secret not in call_result.full_text
    assert secret_head not in call_result.full_text
    assert secret_head not in call_result.text

    store = MCPResultStore(inline_max_chars=200, preview_chars=100, max_artifact_bytes=max_bytes)
    slice_tool = build_mcp_result_slice_tool(store=store)
    cfg = _run_config(run_id='run-boundary', user_id='owner-b')
    with run_credential_scope('run-boundary', owner_id='owner-b'):
        scope = resolve_active_run_scope(cfg)
        preview = json.loads(
            mcp_result_envelope('docs', 'fetch_boundary', call_result, result_store=store, scope=scope)
        )
        assert MCP_RESULT_CAPPED_WARNING in preview['warnings']
        total = preview['data']['result_bounds']['total_chars']
        tail_slice = json.loads(
            await slice_tool.ainvoke(
                {'artifact_ref': preview['artifact_ref'], 'offset': max(0, total - 200), 'limit': 400},
                config=cfg,
            )
        )

    assert tail_slice['status'] == 'ok'
    assert MCP_RESULT_CAPPED_WARNING in tail_slice['warnings']
    assert secret_head not in tail_slice['data']['text']
    assert secret not in tail_slice['data']['text']


async def test_mixed_text_and_structured_channels_are_both_preserved() -> None:
    """Смешанный ответ `text` + `structured` не теряет ни один из каналов при pass-by-reference."""
    store = MCPResultStore(inline_max_chars=400, preview_chars=150, max_artifact_bytes=65_536)
    slice_tool = build_mcp_result_slice_tool(store=store)
    cfg = _run_config(run_id='run-mixed', user_id='owner-m')

    # Сценарий 1: крупный text + компактный structured -> structured остаётся inline в превью.
    large_text_result = MCPCallResult(
        text='T' * 2_000,
        full_text='T' * 2_000,
        structured={'count': 42, 'source': 'crm'},
    )
    # Сценарий 2: непустой text + крупный truncated structured -> оба канала попадают в JSON-артефакт.
    items = [f'row-{idx:03d}-' + ('x' * 110) for idx in range(250)]
    sdk_mixed = types.CallToolResult(
        content=[types.TextContent(type='text', text='SUMMARY-HEADER-TEXT')],
        structured_content={'items': items, 'tail': 'MIXED-TAIL'},
    )
    mixed_call_result = await _call_tool(
        cast('Any', _FakeSession(sdk_mixed)),
        'mixed_query',
        {},
        max_stored_bytes=65_536,
    )

    with run_credential_scope('run-mixed', owner_id='owner-m'):
        scope = resolve_active_run_scope(cfg)
        env1 = json.loads(mcp_result_envelope('docs', 'large_text', large_text_result, result_store=store, scope=scope))
        assert env1['artifact_ref'] is not None
        assert env1['data']['structured'] == {'count': 42, 'source': 'crm'}

        env2 = json.loads(
            mcp_result_envelope('docs', 'mixed_query', mixed_call_result, result_store=store, scope=scope)
        )
        assert env2['artifact_ref'] is not None
        assert env2['data']['result_bounds']['content_kind'] == 'json'

        chunks: list[str] = []
        offset = 0
        while True:
            part = json.loads(
                await slice_tool.ainvoke(
                    {'artifact_ref': env2['artifact_ref'], 'offset': offset, 'limit': 8_000},
                    config=cfg,
                )
            )
            chunks.append(part['data']['text'])
            if not part['data']['result_bounds']['has_more']:
                break
            offset = part['data']['result_bounds']['next_offset']

    combined_payload = json.loads(''.join(chunks))
    assert combined_payload['text'] == 'SUMMARY-HEADER-TEXT'
    assert combined_payload['structured']['tail'] == 'MIXED-TAIL'


async def test_small_max_stored_bytes_does_not_silently_cut_inline_or_error_text() -> None:
    """Низкий `max_stored_bytes` не обрезает тихо inline/write/error текст короче 20k символов."""
    body = ('M' * 9_990) + 'END-10K-OK'
    assert len(body) == 10_000

    # Ошибочный ответ 10k при max_stored_bytes=4096 должен остаться целым (без молчаливого среза).
    err_sdk = types.CallToolResult(content=[types.TextContent(type='text', text=body)], is_error=True)
    err_res = await _call_tool(cast('Any', _FakeSession(err_sdk)), 'err_tool', {}, max_stored_bytes=4_096)
    assert err_res.is_error is True
    assert err_res.text == body
    assert err_res.full_text is None

    # Успешный ответ 10k при max_stored_bytes=4096: inline text сохраняет 10k целиком
    # (для write-инструментов), а full_text честно ограничен 4096 с флагом source_truncated.
    ok_sdk = types.CallToolResult(content=[types.TextContent(type='text', text=body)])
    ok_res = await _call_tool(cast('Any', _FakeSession(ok_sdk)), 'ok_tool', {}, max_stored_bytes=4_096)
    assert ok_res.text == body
    assert ok_res.full_text is not None
    assert len(ok_res.full_text.encode('utf-8')) <= 4_096
    assert ok_res.full_text_truncated is True


def test_store_secret_masker_preserves_valid_json_and_non_secret_numbers() -> None:
    """Defense-in-depth маскировка не портит JSON-ключи и обычные номера/счётчики, но маскирует токены."""
    store = MCPResultStore(inline_max_chars=50, preview_chars=30, max_artifact_bytes=8_192)
    doc = {
        'inn': '7707083893',
        'token_count': 42,
        'password_policy': 'min_12_chars',
        'secret_note': 'ghp_1234567890abcdefghijklmnopqrstuvwxyzABCD',
        'items': ['ok'] * 20,
    }
    raw_json = json.dumps(doc, ensure_ascii=False)
    stored = store.put(
        run_id='run-json-mask',
        owner_id='owner-j',
        server='docs',
        tool='fetch',
        payload=raw_json,
        content_kind='json',
    )
    assert stored is not None
    full_slice = store.read_slice(
        artifact_ref=stored.artifact_ref,
        run_id='run-json-mask',
        owner_id='owner-j',
        offset=0,
        limit=4_000,
    )
    assert full_slice is not None
    parsed = json.loads(full_slice.text)
    assert parsed['inn'] == '7707083893'
    assert parsed['token_count'] == 42
    assert parsed['password_policy'] == 'min_12_chars'
    assert 'ghp_1234567890' not in parsed['secret_note']


async def test_boundary_redaction_probes_a_b_c_never_leak_secret_prefix() -> None:
    """Регрессия проб A/B/C: невидимые символы, повторы длинных секретов и structured-строки не дают утечки префикса."""
    # Проба A: 2000 x U+200B (6000 байт в UTF-8, > старого overhang 4096) + секрет на границе 256 KiB.
    secret_a = 'SECRET_PROBE_A_1234567890_ABCDEF'
    cap_a = 262_144
    prefix_a = ('\u200b' * 2_000) + ('a' * (cap_a - 24))
    raw_a = prefix_a + secret_a + ('z' * 500)
    res_a = await _call_tool(
        cast('Any', _FakeSession(types.CallToolResult(content=[types.TextContent(type='text', text=raw_a)]))),
        'probe_a',
        {},
        redactor=SecretRedactor([secret_a]),
        max_stored_bytes=cap_a,
    )
    assert res_a.full_text is not None
    assert res_a.full_text_truncated is True
    assert secret_a not in res_a.full_text
    assert secret_a[:12] not in res_a.full_text

    # Проба B: без невидимых символов, 6 повторов 1200-символьного токена сдвигают 7-й повтор через границу лимита.
    secret_b = 'TOKB_' + ('9a8b7c6d5e' * 119) + '_END5'
    assert len(secret_b) == 1_200
    cap_b = 262_144
    echoes = (' ' + secret_b) * 6
    # Ставим 7-й повтор так, чтобы он пересекал границу cap_b после сжатия предыдущих 6 повторов.
    filler_len = cap_b - (len(' [REDACTED]') * 6) - 600
    raw_b = echoes + ('b' * filler_len) + secret_b + ('y' * 500)
    res_b = await _call_tool(
        cast('Any', _FakeSession(types.CallToolResult(content=[types.TextContent(type='text', text=raw_b)]))),
        'probe_b',
        {},
        redactor=SecretRedactor([secret_b]),
        max_stored_bytes=cap_b,
    )
    assert res_b.full_text is not None
    assert secret_b not in res_b.full_text
    assert secret_b[:24] not in res_b.full_text
    assert secret_b[:24] not in res_b.text

    # Проба C: строковое поле structuredContent со сжатием от U+200B и секретом на границе inline 4000 символов.
    secret_c = 'SECRET_PROBE_C_1234567890_ZYXWVU'
    field_c = ('\u200b' * 5_000) + ('c' * (4_000 - 24)) + secret_c + ('w' * 200)
    res_c = await _call_tool(
        cast(
            'Any',
            _FakeSession(
                types.CallToolResult(
                    content=[types.TextContent(type='text', text='ok')],
                    structured_content={'note': field_c},
                )
            ),
        ),
        'probe_c',
        {},
        redactor=SecretRedactor([secret_c]),
    )
    assert res_c.structured is not None
    inline_note = str(res_c.structured['note'])
    assert secret_c not in inline_note
    assert secret_c[:12] not in inline_note


async def test_probe_d_full_text_at_cap_does_not_drop_large_structured() -> None:
    """Проба D: когда `full_text` целиком занимает `max_artifact_bytes`, крупный `structured` сохраняется вместе с ним."""
    max_bytes = 16_384
    store = MCPResultStore(
        inline_max_chars=500,
        preview_chars=200,
        max_artifact_bytes=max_bytes,
        max_total_bytes=65_536,
        max_slice_chars=8_000,
    )
    slice_tool = build_mcp_result_slice_tool(store=store)
    cfg = _run_config(run_id='run-probe-d', user_id='owner-d')

    # full_text целиком заполняет max_bytes, а structured > inline_max_chars (~2.5 KB).
    structured_doc = {'rows': [f'item-{i:03d}-' + ('s' * 30) for i in range(55)], 'marker': 'PROBE-D-MARKER'}
    assert len(json.dumps(structured_doc)) > store.inline_max_chars
    call_result = MCPCallResult(
        text='X' * max_bytes,
        full_text='X' * max_bytes,
        full_text_truncated=True,
        content_kind='text',
        structured=structured_doc,
    )

    with run_credential_scope('run-probe-d', owner_id='owner-d'):
        scope = resolve_active_run_scope(cfg)
        preview = json.loads(mcp_result_envelope('docs', 'probe_d', call_result, result_store=store, scope=scope))
        assert preview['artifact_ref'] is not None
        assert MCP_RESULT_CAPPED_WARNING in preview['warnings']
        assert preview['data']['result_bounds']['content_kind'] == 'json'

        chunks: list[str] = []
        offset = 0
        while True:
            part = json.loads(
                await slice_tool.ainvoke(
                    {'artifact_ref': preview['artifact_ref'], 'offset': offset, 'limit': 8_000},
                    config=cfg,
                )
            )
            assert part['status'] == 'ok'
            chunks.append(part['data']['text'])
            if not part['data']['result_bounds']['has_more']:
                break
            offset = part['data']['result_bounds']['next_offset']

    parsed = json.loads(''.join(chunks))
    assert parsed['structured']['marker'] == 'PROBE-D-MARKER'
    assert len(parsed['structured']['rows']) == 55
    assert parsed['text'].startswith('XXXX')
