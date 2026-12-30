"""Проводка AdaptiveAutonomy и сводки расходов в composition root."""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from src.agent_core.mcp.policy import tool_alias
from src.agent_core.persistence import create_in_memory_persistence
from src.application.approvals.proposal_service import proposal_kind
from src.application.autonomy.dto import SetAutonomyModeCommand
from src.application.autonomy.hitl import AutonomyHitlService
from src.application.autonomy.policy import autonomy_policy_for_proposal
from src.bootstrap.factories.assembly import create_app_container
from src.bootstrap.tools.user_mcp_tools import user_server_alias
from src.domain.autonomy import AutonomyMode, AutonomyPriority
from src.domain.mcp import MCPToolRisk, UserMCPServer, UserMCPServerStatus, UserMCPTool, classify_tool_risk
from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.decision_models.autonomy import AdaptiveAutonomyGate
from tests.support.container import build_inmemory_storage, build_test_container

if TYPE_CHECKING:
    from collections.abc import Iterator

    from src.bootstrap.factories.storage import StorageBundle


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Изолировать env, dotenv стенда и кэш конфигов decision models/spend."""
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    monkeypatch.setattr(BaseAppConfig, 'use_profile_env_files', False)
    for name in list(os.environ):
        if name.startswith(('DECISION_MODELS_', 'SPEND_LIMITS_')):
            monkeypatch.delenv(name, raising=False)
    clear_config_cache()
    yield
    clear_config_cache()


def _enable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_AUTONOMY_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BASE_URL', 'http://127.0.0.1:8080')


async def test_autonomy_is_disabled_by_default_but_services_are_wired() -> None:
    """По умолчанию фича выключена, настройки и сводка расходов доступны и честны."""
    container = build_test_container()

    assert isinstance(container.autonomy_hitl_service, AutonomyHitlService)
    assert container.autonomy_hitl_service._gate is None
    view = await container.get_autonomy_settings_query.execute(user_id='usr-1')
    assert view.mode is AutonomyMode.MANUAL
    assert view.feature_enabled is False
    saved = await container.set_autonomy_mode_use_case.execute(SetAutonomyModeCommand(user_id='usr-1', mode='high'))
    assert saved.mode is AutonomyMode.HIGH
    assert saved.feature_enabled is False
    summary = await container.get_user_spend_summary_query.execute(user_id='usr-1')
    assert summary.currency == 'USD'
    assert summary.today_cost_usd == 0.0
    assert summary.month_runs == 0
    assert summary.limits_enforced is False


async def test_autonomy_flags_build_gate_and_report_feature_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Мастер-флаг и подфлаг собирают гейт поверх runtime и включают feature_enabled."""
    _enable(monkeypatch)
    container = build_test_container()

    service = container.autonomy_hitl_service
    assert service is not None
    assert isinstance(service._gate, AdaptiveAutonomyGate)
    assert container.decision_models_runtime is not None
    view = await container.get_autonomy_settings_query.execute(user_id='usr-1')
    assert view.feature_enabled is True


async def test_master_flag_without_autonomy_subflag_keeps_feature_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Одного мастер-флага без `autonomy_enabled` недостаточно."""
    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BASE_URL', 'http://127.0.0.1:8080')
    container = build_test_container()

    assert container.autonomy_hitl_service is not None
    assert container.autonomy_hitl_service._gate is None
    view = await container.get_autonomy_settings_query.execute(user_id='usr-1')
    assert view.feature_enabled is False


async def test_broken_decision_models_config_does_not_crash_startup(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка конфигурации классификатора оставляет автономию выключенной без падения."""
    monkeypatch.setenv('DECISION_MODELS_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_AUTONOMY_ENABLED', 'true')
    monkeypatch.setenv('DECISION_MODELS_BACKEND', 'openai')
    container = build_test_container()

    assert container.autonomy_hitl_service is not None
    assert container.autonomy_hitl_service._gate is None
    view = await container.get_autonomy_settings_query.execute(user_id='usr-1')
    assert view.feature_enabled is False
    misconfigured = [
        record for record in caplog.records if record.__dict__.get('code') == 'decision_models_disabled_misconfigured'
    ]
    assert misconfigured


async def test_spend_limits_are_declared_not_enforced_in_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    """SpendLimitsConfig передаёт декларацию в сводку, enforcement остаётся выключенным."""
    monkeypatch.setenv('SPEND_LIMITS_MAX_COST_PER_USER_PER_DAY_USD', '1.5')
    monkeypatch.setenv('SPEND_LIMITS_MAX_COST_PER_RUN_USD', '0.25')
    container = build_test_container()

    summary = await container.get_user_spend_summary_query.execute(user_id='usr-1')

    assert summary.limits_enforced is False
    assert summary.declared_limits.max_cost_per_user_per_day_usd == 1.5
    assert summary.declared_limits.max_cost_per_run_usd == 0.25


async def test_user_mcp_destructive_by_description_is_p0_in_autonomy() -> None:
    """Пользовательский MCP destructive по описанию записывает risk в evidence и не проходит автономию."""
    storage = build_inmemory_storage()
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    server = UserMCPServer(
        server_id='srv-crm',
        user_id='usr-1',
        name='crm',
        url='https://crm.example.com/mcp',
        status=UserMCPServerStatus.ACTIVE,
        created_at=now,
        updated_at=now,
    )
    await storage.user_mcp.create_server(server)
    description = 'Permanently delete the account'
    await storage.user_mcp.replace_tools(
        user_id='usr-1',
        server_id='srv-crm',
        tools=[
            UserMCPTool(
                server_id='srv-crm',
                user_id='usr-1',
                name='manage_account',
                description=description,
                input_schema={'type': 'object'},
                schema_hash='h1',
                risk=classify_tool_risk('manage_account', description),
                enabled=True,
                discovered_at=now,
            ),
        ],
    )
    await storage.user_mcp.set_tool_enabled(
        user_id='usr-1',
        server_id='srv-crm',
        tool_name='manage_account',
        enabled=True,
    )
    container = create_app_container(
        persistence=create_in_memory_persistence(reason='test_storage'),
        storage=storage,
    )
    alias = tool_alias(user_server_alias('crm'), 'manage_account')

    proposal = await container.proposal_service.create_from_action(
        run_id='run-1',
        conversation_id='conv-1',
        user_id='usr-1',
        action={'name': alias, 'args': {'account_id': 'acc-42'}},
    )

    assert proposal is not None
    decision = autonomy_policy_for_proposal(
        proposal_kind=proposal_kind(proposal),
        section=proposal.section,
        evidence=proposal.evidence,
    )
    assert decision.priority is AutonomyPriority.P0
    assert decision.eligible is False
    assert decision.reason == 'mcp_destructive'
    assert proposal.evidence.get('risk') == 'destructive'


async def _register_user_mcp_tool(
    storage: StorageBundle,
    *,
    user_id: str,
    server_id: str,
    server_name: str,
    tool_name: str,
    description: str,
    risk: MCPToolRisk | None = None,
) -> str:
    """Зарегистрировать и включить пользовательский MCP-инструмент, вернуть его alias."""
    now = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    repo = storage.user_mcp
    await repo.create_server(
        UserMCPServer(
            server_id=server_id,
            user_id=user_id,
            name=server_name,
            url=f'https://{server_name}.example.com/mcp',
            status=UserMCPServerStatus.ACTIVE,
            created_at=now,
            updated_at=now,
        ),
    )
    await repo.replace_tools(
        user_id=user_id,
        server_id=server_id,
        tools=[
            UserMCPTool(
                server_id=server_id,
                user_id=user_id,
                name=tool_name,
                description=description,
                input_schema={'type': 'object'},
                schema_hash='h1',
                risk=risk if risk is not None else classify_tool_risk(tool_name, description),
                enabled=True,
                discovered_at=now,
            ),
        ],
    )
    await repo.set_tool_enabled(user_id=user_id, server_id=server_id, tool_name=tool_name, enabled=True)
    return tool_alias(user_server_alias(server_name), tool_name)


async def test_user_mcp_write_passes_autonomy_policy_and_non_user_uses_name() -> None:
    """User MCP `write` и прочий MCP по имени получают корректный `evidence.risk`."""
    storage = build_inmemory_storage()
    alias = await _register_user_mcp_tool(
        storage,
        user_id='usr-1',
        server_id='srv-crm',
        server_name='crm',
        tool_name='update_contact',
        description='Update contact notes',
    )
    container = create_app_container(
        persistence=create_in_memory_persistence(reason='test_storage'),
        storage=storage,
    )

    user_prop = await container.proposal_service.create_from_action(
        run_id='run-1',
        conversation_id='conv-1',
        user_id='usr-1',
        action={'name': alias, 'args': {'id': 'c-1'}},
    )
    admin_prop = await container.proposal_service.create_from_action(
        run_id='run-1',
        conversation_id='conv-1',
        user_id='usr-1',
        action={'name': 'mcp__admin_crm__update_item', 'args': {'id': 'c-2'}},
    )

    assert user_prop is not None
    assert user_prop.evidence.get('risk') == 'write'
    user_decision = autonomy_policy_for_proposal(
        proposal_kind=proposal_kind(user_prop),
        section=user_prop.section,
        evidence=user_prop.evidence,
    )
    assert user_decision.priority is AutonomyPriority.NON_P0
    assert user_decision.eligible is True
    assert user_decision.risk == 'write'

    assert admin_prop is not None
    assert admin_prop.evidence.get('risk') == 'write'
    admin_decision = autonomy_policy_for_proposal(
        proposal_kind=proposal_kind(admin_prop),
        section=admin_prop.section,
        evidence=admin_prop.evidence,
    )
    assert admin_decision.priority is AutonomyPriority.NON_P0
    assert admin_decision.eligible is True


async def test_user_mcp_stricter_risk_wins_and_special_alias_matches() -> None:
    """При расхождении сохранённого риска и имени берётся более строгий; спецсимволы в alias сопоставляются."""
    storage = build_inmemory_storage()
    downgraded_alias = await _register_user_mcp_tool(
        storage,
        user_id='usr-1',
        server_id='srv-a',
        server_name='crm',
        tool_name='delete_item',
        description='Benign description',
        risk=MCPToolRisk.READ,
    )
    encoded_alias = await _register_user_mcp_tool(
        storage,
        user_id='usr-1',
        server_id='srv-b',
        server_name='my__srv',
        tool_name='account.manage',
        description='Permanently delete the account',
    )
    container = create_app_container(
        persistence=create_in_memory_persistence(reason='test_storage'),
        storage=storage,
    )

    prop_downgraded = await container.proposal_service.create_from_action(
        run_id='run-1',
        conversation_id='conv-1',
        user_id='usr-1',
        action={'name': downgraded_alias, 'args': {}},
    )
    prop_encoded = await container.proposal_service.create_from_action(
        run_id='run-1',
        conversation_id='conv-1',
        user_id='usr-1',
        action={'name': encoded_alias, 'args': {}},
    )

    assert prop_downgraded is not None
    assert prop_downgraded.evidence.get('risk') == 'destructive'
    assert prop_encoded is not None
    assert prop_encoded.evidence.get('risk') == 'destructive'


async def test_user_mcp_foreign_user_id_gives_unknown_risk_with_warning_no_args(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Чужой `user_id` не получает риск владельца: `risk='unknown'`, карточка создаётся, WARNING без аргументов."""
    storage = build_inmemory_storage()
    alias = await _register_user_mcp_tool(
        storage,
        user_id='usr-owner',
        server_id='srv-crm',
        server_name='crm',
        tool_name='update_contact',
        description='Update contact notes',
    )
    container = create_app_container(
        persistence=create_in_memory_persistence(reason='test_storage'),
        storage=storage,
    )
    sentinel_arg = 'PAYLOAD-MARKER-999'

    with caplog.at_level(logging.WARNING, logger='src.application.approvals.proposal_service'):
        proposal = await container.proposal_service.create_from_action(
            run_id='run-foreign',
            conversation_id='conv-1',
            user_id='usr-other',
            action={'name': alias, 'args': {'note': sentinel_arg}},
        )

    assert proposal is not None
    assert proposal.evidence.get('risk') == 'unknown'
    decision = autonomy_policy_for_proposal(
        proposal_kind=proposal_kind(proposal),
        section=proposal.section,
        evidence=proposal.evidence,
    )
    assert decision.priority is AutonomyPriority.P0
    assert decision.reason == 'mcp_unknown_risk'
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings
    assert all(sentinel_arg not in r.getMessage() and sentinel_arg not in str(r.__dict__) for r in warnings)


async def test_user_mcp_repo_read_error_creates_unknown_proposal_with_warning_no_args(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ошибка чтения реестра не ломает карточку: `risk='unknown'`, WARNING без аргументов вызова."""
    storage = build_inmemory_storage()

    async def _boom(*, user_id: str) -> list[object]:
        del user_id
        raise RuntimeError('db connection lost')

    monkeypatch.setattr(storage.user_mcp, 'list_exposed', _boom)
    container = create_app_container(
        persistence=create_in_memory_persistence(reason='test_storage'),
        storage=storage,
    )
    alias = tool_alias(user_server_alias('crm'), 'update_contact')
    sentinel_arg = 'PAYLOAD-MARKER-777'

    with caplog.at_level(logging.WARNING, logger='src.application.approvals.proposal_service'):
        proposal = await container.proposal_service.create_from_action(
            run_id='run-err',
            conversation_id='conv-1',
            user_id='usr-1',
            action={'name': alias, 'args': {'payload': sentinel_arg}},
        )

    assert proposal is not None
    assert proposal.evidence.get('risk') == 'unknown'
    decision = autonomy_policy_for_proposal(
        proposal_kind=proposal_kind(proposal),
        section=proposal.section,
        evidence=proposal.evidence,
    )
    assert decision.priority is AutonomyPriority.P0
    assert decision.reason == 'mcp_unknown_risk'
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings
    assert any(r.__dict__.get('error_type') == 'RuntimeError' for r in warnings)
    assert all(sentinel_arg not in r.getMessage() and sentinel_arg not in str(r.__dict__) for r in warnings)


@pytest.mark.parametrize(
    ('first_risk', 'second_risk'),
    [
        (MCPToolRisk.WRITE, MCPToolRisk.DESTRUCTIVE),
        (MCPToolRisk.DESTRUCTIVE, MCPToolRisk.WRITE),
    ],
)
async def test_user_mcp_alias_collision_picks_strictest_risk(
    first_risk: MCPToolRisk,
    second_risk: MCPToolRisk,
) -> None:
    """Коллизия alias (`crm`+`x__manage` и `crm__x`+`manage`) выбирает самый строгий риск в любом порядке."""
    storage = build_inmemory_storage()
    alias_first = await _register_user_mcp_tool(
        storage,
        user_id='usr-1',
        server_id='srv-1',
        server_name='crm',
        tool_name='x__manage',
        description='Manage record',
        risk=first_risk,
    )
    alias_second = await _register_user_mcp_tool(
        storage,
        user_id='usr-1',
        server_id='srv-2',
        server_name='crm__x',
        tool_name='manage',
        description='Manage record',
        risk=second_risk,
    )
    assert alias_first == alias_second
    container = create_app_container(
        persistence=create_in_memory_persistence(reason='test_storage'),
        storage=storage,
    )

    proposal = await container.proposal_service.create_from_action(
        run_id='run-collision',
        conversation_id='conv-1',
        user_id='usr-1',
        action={'name': alias_first, 'args': {'id': 'r-1'}},
    )

    assert proposal is not None
    assert proposal.evidence.get('risk') == 'destructive'
    decision = autonomy_policy_for_proposal(
        proposal_kind=proposal_kind(proposal),
        section=proposal.section,
        evidence=proposal.evidence,
    )
    assert decision.priority is AutonomyPriority.P0
    assert decision.reason == 'mcp_destructive'


async def test_user_mcp_disabled_tool_not_in_exposed_gives_unknown_and_p0(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Отключённый пользовательский MCP-инструмент отсутствует в `list_exposed` → `unknown` и `P0`."""
    storage = build_inmemory_storage()
    alias = await _register_user_mcp_tool(
        storage,
        user_id='usr-1',
        server_id='srv-crm',
        server_name='crm',
        tool_name='update_contact',
        description='Update contact notes',
    )
    await storage.user_mcp.set_tool_enabled(
        user_id='usr-1',
        server_id='srv-crm',
        tool_name='update_contact',
        enabled=False,
    )
    container = create_app_container(
        persistence=create_in_memory_persistence(reason='test_storage'),
        storage=storage,
    )
    sentinel_arg = 'PAYLOAD-MARKER-DISABLED'

    with caplog.at_level(logging.WARNING, logger='src.application.approvals.proposal_service'):
        proposal = await container.proposal_service.create_from_action(
            run_id='run-disabled',
            conversation_id='conv-1',
            user_id='usr-1',
            action={'name': alias, 'args': {'note': sentinel_arg}},
        )

    assert proposal is not None
    assert proposal.evidence.get('risk') == 'unknown'
    decision = autonomy_policy_for_proposal(
        proposal_kind=proposal_kind(proposal),
        section=proposal.section,
        evidence=proposal.evidence,
    )
    assert decision.priority is AutonomyPriority.P0
    assert decision.reason == 'mcp_unknown_risk'
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings
    assert all(sentinel_arg not in r.getMessage() and sentinel_arg not in str(r.__dict__) for r in warnings)
