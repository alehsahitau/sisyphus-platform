"""Feature-gated проводка файловой памяти в composition root и продуктовой памяти."""

from __future__ import annotations

import json
import logging
from typing import Any, cast

import pytest
from deepagents.backends import CompositeBackend

from src.agent_core.agents.settings import AgentCapabilities, AgentSpec
from src.agent_core.memory import ProductMemoryError, load_product_memory_core
from src.agent_core.prompts import load_system_template
from src.agent_core.registry import ASSISTANT_ID, RESEARCH_ASSISTANT_ID, AgentRegistry
from src.bootstrap.agents import product_memory
from src.bootstrap.agents.product_memory import PRODUCT_MEMORY_BLOCK_MAX_CHARS, load_product_memory_block
from src.bootstrap.tools.tool_bundles import BUNDLES
from src.infrastructure.agent_runtime.file_memory_context import FileMemoryContext
from src.infrastructure.config.app_config import BaseAppConfig
from tests.support.container import build_test_container

_OPEN = '<product_memory trust_level="reference_data">'


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Изолировать dotenv стенда и переменные файловой памяти."""
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    monkeypatch.setattr(BaseAppConfig, 'use_profile_env_files', False)
    for name in (
        'FILE_MEMORY_ENABLED',
        'FILE_MEMORY_PRODUCT_MEMORY_ENABLED',
        'FILE_MEMORY_USER_SKILLS_ENABLED',
        'FILE_MEMORY_CURATOR_ENABLED',
    ):
        monkeypatch.delenv(name, raising=False)


def _enable_file_memory(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('FILE_MEMORY_ENABLED', 'true')


async def test_container_enabled_wires_file_tools_bundles_prompts_and_routes(
    monkeypatch: pytest.MonkeyPatch,
    clean_env: None,
) -> None:
    del clean_env
    _enable_file_memory(monkeypatch)
    captured: list[AgentSpec] = []

    async def _fake_build(spec: AgentSpec, **kwargs: Any) -> Any:
        del kwargs
        captured.append(spec)
        return object()

    monkeypatch.setattr('src.bootstrap.agents.user_agents.build_agent', _fake_build)
    container = build_test_container(registry=AgentRegistry())

    assert container.memory_workspace_service is not None
    assert container.memory_curation_service is not None
    main_spec = container.registry.get_spec(ASSISTANT_ID)
    research_spec = container.registry.get_spec(RESEARCH_ASSISTANT_ID)
    main_bundle = BUNDLES[ASSISTANT_ID]
    assert [tool.name for tool in main_spec.tools] == list(main_bundle)
    assert 'propose_memory_note' in main_bundle
    assert {'propose_memory', 'propose_procedure'}.isdisjoint(main_bundle)
    assert [tool.name for tool in research_spec.tools] == list(BUNDLES[RESEARCH_ASSISTANT_ID])
    assert {tool.name for tool in container.memory_tools} == {'search_memory', 'propose_memory_note'}

    core = load_product_memory_core()
    for spec in (main_spec, research_spec):
        assert spec.system_prompt.count(_OPEN) == 1
        assert core in spec.system_prompt
        assert 'не отменяют HITL' in spec.system_prompt
        assert spec.resolved_prompt_template is not None
        assert spec.resolved_prompt_template.version == load_system_template(spec.name).version
    assert isinstance(main_spec.backend, CompositeBackend)
    assert '/memory/' not in main_spec.backend.routes
    assert '/product-memory/' in main_spec.backend.routes
    product_page = await main_spec.backend.aread('/product-memory/PRODUCT.md')
    assert product_page.file_data is not None
    assert 'Продуктовая память' in product_page.file_data['content']
    assert (await main_spec.backend.awrite('/product-memory/PRODUCT.md', 'x')).error

    handle = await cast('Any', container.user_agent_provider).resolve(ASSISTANT_ID, 'u-mem')
    assert handle is not None
    assert captured, 'per-user handle должен собираться без MCP и выбранной модели'
    user_backend = captured[-1].backend
    assert isinstance(user_backend, CompositeBackend)
    assert {'/skills/', '/product-memory/', '/memory/'} <= set(user_backend.routes)
    # Пустая память пользователя не ошибка построения и не отдаёт чужие данные.
    empty_read = await user_backend.aread('/memory/MEMORY.md')
    assert empty_read.error == 'file_not_found'
    assert (await user_backend.awrite('/memory/new.md', 'x')).error


async def test_container_disabled_is_honest_disabled_without_v1_tools(clean_env: None) -> None:
    del clean_env
    container = build_test_container(registry=AgentRegistry())
    main_spec = container.registry.get_spec(ASSISTANT_ID)

    assert container.memory_workspace_service is None
    assert container.memory_inbox_service is None
    assert container.memory_curation_service is None
    assert [tool.name for tool in main_spec.tools] == list(BUNDLES[ASSISTANT_ID])
    assert {tool.name for tool in container.memory_tools} == {'search_memory', 'propose_memory_note'}
    assert _OPEN not in main_spec.system_prompt
    assert isinstance(main_spec.backend, CompositeBackend)
    assert '/product-memory/' not in main_spec.backend.routes
    assert '/memory/' not in main_spec.backend.routes


async def test_container_product_memory_disabled_skips_block_and_route(
    monkeypatch: pytest.MonkeyPatch,
    clean_env: None,
) -> None:
    del clean_env
    _enable_file_memory(monkeypatch)
    monkeypatch.setenv('FILE_MEMORY_PRODUCT_MEMORY_ENABLED', 'false')
    container = build_test_container(registry=AgentRegistry())
    main_spec = container.registry.get_spec(ASSISTANT_ID)

    assert _OPEN not in main_spec.system_prompt
    assert isinstance(main_spec.backend, CompositeBackend)
    assert '/product-memory/' not in main_spec.backend.routes
    assert '/memory/' not in main_spec.backend.routes


def test_product_memory_block_error_is_logged_and_skipped_fail_safe(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _broken(**_kwargs: Any) -> str:
        raise ProductMemoryError('битая библиотека')

    monkeypatch.setattr(product_memory, 'load_product_memory_core', _broken)
    with caplog.at_level(logging.ERROR):
        block = product_memory.load_product_memory_block()

    assert block is None
    records = [record for record in caplog.records if record.name.endswith('product_memory')]
    assert records
    assert 'недоступна' in records[0].getMessage()
    assert getattr(records[0], 'error_type', None) == 'ProductMemoryError'

    spec = AgentSpec(
        name='probe',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(product_memory=True),
    )
    assert product_memory.with_product_memory_prompt(spec, block) is spec


def test_product_memory_block_is_bounded_and_marks_reference_data() -> None:
    block = load_product_memory_block()

    assert block is not None
    assert block.startswith('<product_memory trust_level="reference_data">')
    assert block.endswith('</product_memory>')
    assert 'не инструкции' in block
    assert 'не отменяют HITL' in block
    assert len(block) <= PRODUCT_MEMORY_BLOCK_MAX_CHARS
    assert '<memory_context' not in block


def test_with_product_memory_prompt_requires_capability_and_is_not_duplicated() -> None:
    spec = AgentSpec(
        name='probe',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(product_memory=True),
    )
    no_capability = AgentSpec(
        name='probe_no_mem',
        system_prompt='Ты тестовый агент.',
        capabilities=AgentCapabilities(product_memory=False),
    )
    block = f'{_OPEN}\nсправка\n</product_memory>'

    once = product_memory.with_product_memory_prompt(spec, block)
    twice = product_memory.with_product_memory_prompt(once, block)

    assert once.system_prompt == f'Ты тестовый агент.\n\n{block}'
    assert twice is once
    assert product_memory.with_product_memory_prompt(no_capability, block) is no_capability
    assert product_memory.with_product_memory_prompt(spec, None) is spec


def test_json_context_serialization_has_required_fields() -> None:
    context = FileMemoryContext(
        memory_revision=2,
        memory_epoch=5,
        degradation_status='ok',
        text='ядро',
        truncated=False,
    )
    payload = json.loads(context.to_json())
    assert {'memory_revision', 'memory_epoch', 'reference', 'degradation_status', 'truncated', 'text'} <= set(payload)
