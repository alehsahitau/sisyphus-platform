# ruff: noqa: S105, S106 - тестовые ключи не являются секретами
"""Интеграция Secret Vault в LLM/MCP: metadata, egress-guard и отзыв."""

from __future__ import annotations

from typing import Any

import pytest
from tests.support.secrets import build_test_secrets_service, save_test_secret
from tests.support.storage import InMemoryUserLLMProviderRepository, InMemoryUserMCPRepository

from src.application.errors import InvalidCommandError, MCPUnavailableError
from src.application.llm.dto import AddUserLLMProviderCommand, DeleteUserLLMProviderCommand
from src.application.llm.service import UserLLMProviderPolicy, UserLLMProviderService
from src.application.mcp.dto import (
    AddUserMCPServerCommand,
    DeleteUserMCPServerCommand,
    RefreshUserMCPToolsCommand,
    SaveUserMCPTokenCommand,
    UserMCPServersQuery,
)
from src.application.mcp.service import UserMCPPolicy, UserMCPService
from src.application.secrets.run_context import RunSecretAccess, resolve_egress_secret, set_run_secret_access
from src.domain.mcp import DiscoveredMCPTool
from src.domain.secret_bindings import llm_provider_binding_key, mcp_server_binding_key
from src.domain.secret_egress import SecretEgressViolationError
from src.domain.secrets_vault import (
    SecretScope,
    SecretVaultSecretNotFoundError,
    SecretVaultSecretRevokedError,
)

_USER = 'usr_vault'
_OTHER = 'usr_other'
_LLM_KEY = 'sk-live-runtime-secret-123456'
_MCP_TOKEN = 'mcp-live-token-123456'


class _Probe:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def probe(self, provider: Any, *, api_key: str) -> tuple[bool | None, str]:
        del provider
        self.calls.append(api_key)
        return True, 'answered'


class _Discovery:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple[str, Any, tuple[str, ...]]] = []

    async def list_tools(
        self,
        *,
        url: str,
        token: Any = None,
        allowed_hosts: Any = (),
    ) -> list[DiscoveredMCPTool]:
        self.calls.append((url, token, tuple(getattr(allowed_hosts, '__iter__', lambda: ())())))
        if self.fail:
            raise RuntimeError('discovery down')
        return [DiscoveredMCPTool(name='list_jobs', input_schema={'type': 'object'})]


async def _llm_service(secrets: Any, probe: _Probe) -> tuple[UserLLMProviderService, Any]:
    repo = InMemoryUserLLMProviderRepository()
    service = UserLLMProviderService(
        repository=repo,
        policy=UserLLMProviderPolicy(enabled=True),
        id_factory=lambda: 'p1',
        probe=probe,
        secrets=secrets,
    )
    await service.add(
        AddUserLLMProviderCommand(
            user_id=_USER,
            label='OpenCode',
            base_url='https://api.example.test/v1',
            compatibility='openai_chat',
            default_model='m1',
            models=('m1',),
        )
    )
    return service, repo


async def test_llm_key_saved_in_vault_probed_cleared_and_revoked_on_delete() -> None:
    """Ключ LLM живёт в Vault: metadata в списке, probe из Vault, удаление отзывает."""
    secrets = build_test_secrets_service()
    probe = _Probe()
    service, _repo = await _llm_service(secrets, probe)

    await service.save_key(user_id=_USER, provider_id='p1', api_key=_LLM_KEY)
    listed = await service.list_providers(user_id=_USER)
    assert listed[0].key_configured is True
    assert listed[0].key_hint == 'sk-...3456'
    assert _LLM_KEY not in repr(listed[0])

    ok, reason = await service.probe(user_id=_USER, provider_id='p1')
    assert (ok, reason) == (True, 'answered')
    assert probe.calls == [_LLM_KEY]

    assert await service.clear_key(user_id=_USER, provider_id='p1') is True
    assert (await service.list_providers(user_id=_USER))[0].key_configured is False
    assert await service.probe(user_id=_USER, provider_id='p1') == (False, 'missing_key')
    assert probe.calls == [_LLM_KEY]

    await service.save_key(user_id=_USER, provider_id='p1', api_key=_LLM_KEY)

    await service.delete(DeleteUserLLMProviderCommand(user_id=_USER, provider_id='p1'))
    assert await secrets.list_secrets(_USER, include_revoked=False) == ()
    revoked = await secrets.list_secrets(_USER, include_revoked=True)
    assert revoked
    assert all(item.revoked_at is not None for item in revoked)


async def test_llm_provider_egress_violation_blocks_probe_before_network() -> None:
    """Хост base_url вне allowed_hosts секрета отклоняется до сетевого probe."""
    secrets = build_test_secrets_service()
    probe = _Probe()
    service, _repo = await _llm_service(secrets, probe)
    await secrets.save_secret(
        _USER,
        scope=SecretScope.LLM_PROVIDER,
        binding_key=llm_provider_binding_key('p1'),
        value=_LLM_KEY,
        allowed_hosts=('allowed.example.test',),
    )

    with pytest.raises(SecretEgressViolationError):
        await service.probe(user_id=_USER, provider_id='p1')
    assert probe.calls == []


async def test_mcp_token_saved_to_vault_and_discovery_gets_secret_value() -> None:
    """add_server сохраняет токен в Vault до discovery и не отдаёт сырьё в view."""
    secrets = build_test_secrets_service()
    discovery = _Discovery()
    service = UserMCPService(
        repository=InMemoryUserMCPRepository(),
        discovery=discovery,  # type: ignore[arg-type]
        policy=UserMCPPolicy(enabled=True),
        secrets=secrets,
    )

    view = await service.add_server(
        AddUserMCPServerCommand(
            user_id=_USER,
            name='jobs',
            url='https://mcp.example.com/mcp',
            token=_MCP_TOKEN,
        )
    )

    assert view.token_configured is True
    assert view.token_hint
    assert _MCP_TOKEN not in repr(view)
    called_url, called_token, _hosts = discovery.calls[0]
    assert called_url == 'https://mcp.example.com/mcp'
    assert called_token is not None
    assert called_token.reveal() == _MCP_TOKEN
    metadata = await secrets.get_active_metadata(
        _USER,
        scope=SecretScope.USER_MCP,
        binding_key=mcp_server_binding_key(view.server_id),
    )
    assert metadata is not None
    assert metadata.allowed_hosts == ('mcp.example.com',)
    listed = await service.list_servers(UserMCPServersQuery(user_id=_USER))
    assert listed[0].token_configured is True
    assert listed[0].token_hint == metadata.display_hint

    # save_token обновляет секрет и перечитывает каталог без токена в команде refresh.
    await service.save_token(
        SaveUserMCPTokenCommand(user_id=_USER, server_id=view.server_id, token='mcp-rotated-token-9876')
    )
    assert discovery.calls[-1][1] is not None
    assert discovery.calls[-1][1].reveal() == 'mcp-rotated-token-9876'
    await service.refresh_tools(RefreshUserMCPToolsCommand(user_id=_USER, server_id=view.server_id))
    assert discovery.calls[-1][1].reveal() == 'mcp-rotated-token-9876'

    await service.delete_server(DeleteUserMCPServerCommand(user_id=_USER, server_id=view.server_id))
    assert await secrets.list_secrets(_USER, include_revoked=False) == ()


async def test_mcp_add_rolls_back_secret_when_discovery_fails() -> None:
    """Отказ discovery отзывает только что сохранённый токен и не оставляет сервер."""
    secrets = build_test_secrets_service()
    service = UserMCPService(
        repository=InMemoryUserMCPRepository(),
        discovery=_Discovery(fail=True),  # type: ignore[arg-type]
        policy=UserMCPPolicy(enabled=True),
        secrets=secrets,
    )

    with pytest.raises(MCPUnavailableError):
        await service.add_server(
            AddUserMCPServerCommand(
                user_id=_USER,
                name='jobs',
                url='https://mcp.example.com/mcp',
                token=_MCP_TOKEN,
            )
        )

    assert await service.list_servers(UserMCPServersQuery(user_id=_USER)) == []
    active = await secrets.list_secrets(_USER, include_revoked=False)
    assert active == ()


async def test_mcp_refresh_egress_violation_blocks_before_discovery() -> None:
    """Хост сервера вне allowed_hosts секрета не запускает discovery."""
    secrets = build_test_secrets_service()
    discovery = _Discovery()
    service = UserMCPService(
        repository=InMemoryUserMCPRepository(),
        discovery=discovery,  # type: ignore[arg-type]
        policy=UserMCPPolicy(enabled=True),
        secrets=secrets,
    )
    view = await service.add_server(
        AddUserMCPServerCommand(user_id=_USER, name='jobs', url='https://mcp.example.com/mcp')
    )
    await secrets.save_secret(
        _USER,
        scope=SecretScope.USER_MCP,
        binding_key=mcp_server_binding_key(view.server_id),
        value=_MCP_TOKEN,
        allowed_hosts=('other.example.com',),
    )
    calls_before = len(discovery.calls)

    with pytest.raises(SecretEgressViolationError):
        await service.refresh_tools(RefreshUserMCPToolsCommand(user_id=_USER, server_id=view.server_id))
    assert len(discovery.calls) == calls_before


async def test_mcp_token_required_for_secret_save_without_vault() -> None:
    """Без Secret Vault токен из формы не принимается молча."""
    service = UserMCPService(
        repository=InMemoryUserMCPRepository(),
        discovery=_Discovery(),  # type: ignore[arg-type]
        policy=UserMCPPolicy(enabled=True),
    )
    with pytest.raises(InvalidCommandError, match='Secret Vault'):
        await service.add_server(
            AddUserMCPServerCommand(
                user_id=_USER,
                name='jobs',
                url='https://mcp.example.com/mcp',
                token=_MCP_TOKEN,
            )
        )


async def test_run_secret_ref_owner_boundary_and_egress_guard() -> None:
    """Ссылка запуска разрешается только владельцу и только на разрешённый хост."""
    secrets = build_test_secrets_service()
    metadata, ref = await save_test_secret(
        secrets,
        _USER,
        scope=SecretScope.USER_MCP,
        binding_key=mcp_server_binding_key('srv-1'),
        value=_MCP_TOKEN,
        allowed_hosts=('mcp.example.com',),
    )

    owner_access = RunSecretAccess(user_id=_USER, refs=(ref,), service=secrets)
    value = await owner_access.resolve(
        scope=SecretScope.USER_MCP,
        binding_key=metadata.binding_key,
        target_url='https://mcp.example.com/mcp',
    )
    assert value.reveal() == _MCP_TOKEN
    assert _MCP_TOKEN not in repr(value)

    stranger_access = RunSecretAccess(user_id=_OTHER, refs=(ref,), service=secrets)

    with pytest.raises(SecretVaultSecretNotFoundError):
        await stranger_access.resolve(
            scope=SecretScope.USER_MCP,
            binding_key=metadata.binding_key,
            target_url='https://mcp.example.com/mcp',
        )
    with pytest.raises(SecretEgressViolationError):
        await owner_access.resolve(
            scope=SecretScope.USER_MCP,
            binding_key=metadata.binding_key,
            target_url='https://evil.example.com/mcp',
        )

    await secrets.revoke_secret(_USER, ref.secret_id)
    with pytest.raises(SecretVaultSecretRevokedError):
        await owner_access.resolve(
            scope=SecretScope.USER_MCP,
            binding_key=metadata.binding_key,
            target_url='https://mcp.example.com/mcp',
        )


async def test_resolve_egress_secret_uses_run_context_refs_over_binding() -> None:
    """В контексте запуска используется именно снимок refs, а не активная привязка."""
    secrets = build_test_secrets_service()
    old_metadata, old_ref = await save_test_secret(
        secrets,
        _USER,
        scope=SecretScope.USER_MCP,
        binding_key=mcp_server_binding_key('srv-1'),
        value='old-run-token',
        allowed_hosts=('mcp.example.com',),
    )
    # Ключ успели заменить после accept: новый запуск получит новый ref, старый — старый.
    await save_test_secret(
        secrets,
        _USER,
        scope=SecretScope.USER_MCP,
        binding_key=mcp_server_binding_key('srv-1'),
        value='new-run-token',
        allowed_hosts=('mcp.example.com',),
    )

    previous = set_run_secret_access(RunSecretAccess(user_id=_USER, refs=(old_ref,), service=secrets))
    try:
        resolved = await resolve_egress_secret(
            user_id=_USER,
            scope=SecretScope.USER_MCP,
            binding_key=old_metadata.binding_key,
            target_url='https://mcp.example.com/mcp',
            service=secrets,
        )
    finally:
        set_run_secret_access(previous)
    assert resolved.reveal() == 'new-run-token'  # тот же secret_id обновлён в Vault
    # Ссылка всё ещё непрозрачная и без значения.
    assert not hasattr(old_ref, 'value')
