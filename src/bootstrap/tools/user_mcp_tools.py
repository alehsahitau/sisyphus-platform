"""Сборка LangChain-инструментов пользовательских MCP-серверов.

Отличия от админского `build_mcp_tools`:
    * токен разрешается из Secret Vault на **каждый** вызов по снимку
      `secret_refs` запуска (или активной привязке владельца) с проверкой
      egress-хоста, поэтому скомпилированный агент можно кэшировать между
      сессиями;
    * живая схема инструмента сверяется с `schema_hash`, подтверждённым
      пользователем: подмена сервером каталога даёт отказ, а не скрытое
      исполнение другой операции;
    * перед вызовом повторно проверяется, что сервер активен, а инструмент
      подтверждён: отзыв прав посреди run не должен исполняться;
    * каждый вызов пишется в durable-аудит (без аргументов и результата);
    * клиент создаётся и закрывается внутри вызова — значения не переживают
      запуск и не переиспользуются между пользователями;
    * ответ сервера редактируется от известного значения токена до попадания в
      `ToolMessage`/события;
    * discovery успешного инструмента кэшируется на короткий TTL в пределах
      ревизии, схемы и run-scoped ключа: повторный вызов не делает лишний
      `list_tools`, но схема всё равно сверяется с подтверждённым хешем.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from langchain_core.runnables import RunnableConfig  # noqa: TC002 - инъекция конфига StructuredTool в рантайме
from langchain_core.tools import StructuredTool

from src.agent_core.mcp.client import MCPCallError, MCPCallResult, MCPTimeoutError, MCPToolSpec
from src.agent_core.mcp.policy import tool_alias
from src.agent_core.mcp.run_context import current_run_id, resolve_active_run_scope
from src.agent_core.mcp.settings import MCPConfig, MCPServerConfig
from src.agent_core.mcp.tools import (
    mcp_call_error_message,
    mcp_error_envelope,
    mcp_result_envelope,
    mcp_tool_metadata,
    sanitized_tool_schema,
    tool_description,
)
from src.application.secrets.run_context import resolve_egress_secret
from src.domain.mcp import canonical_schema_hash
from src.domain.secret_bindings import mcp_server_binding_key
from src.domain.secret_egress import SecretEgressViolationError
from src.domain.secrets_vault import SecretScope, SecretVaultError
from src.infrastructure.logging import get_logger
from src.infrastructure.mcp.client import MCPClientManager
from src.infrastructure.security.secret_redaction import (
    SecretRedactor,
    redact_current_secrets,
    register_current_secret,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from src.agent_core.mcp.result_store import MCPResultStore
    from src.application.mcp.dto import ExposedMCPTool
    from src.application.mcp.ports import MCPAuditPort
    from src.application.secrets.service import UserSecretsService

__all__ = ['build_user_mcp_tools', 'user_server_alias']

_log = get_logger(__name__)

#: Префикс namespace пользовательских серверов: не пересекается с админскими.
_USER_PREFIX = 'user_'

#: Reason codes durable-аудита (машинные, без текста ошибки).
REASON_OK = 'OK'
REASON_NOT_ACTIVE = 'NOT_ACTIVE'
REASON_AUTHORIZATION_REQUIRED = 'AUTHORIZATION_REQUIRED'
REASON_SCHEMA_VERSION_MISMATCH = 'SCHEMA_VERSION_MISMATCH'
REASON_TOOL_NOT_FOUND = 'TOOL_NOT_DISCLOSED'
REASON_EXECUTOR_UNAVAILABLE = 'EXECUTOR_UNAVAILABLE'
REASON_UNKNOWN_OUTCOME = 'UNKNOWN_OUTCOME'
REASON_MCP_ERROR = 'MCP_ERROR'

#: Признак write-класса: таймаут такого вызова нельзя ретраить слепо.
_WRITE_RISKS = frozenset({'write', 'destructive'})

#: Запас над внутренним таймаутом клиента: он успевает сообщить, начался ли вызов.
_OUTER_TIMEOUT_GRACE_SEC = 0.5

#: Короткий TTL discovery: между вызовами одного run схема инструмента обычно
#: не меняется, а отзыв/смена каталога приходит новой ревизией или новым графом.
_DISCOVERY_CACHE_TTL_SEC = 5.0

#: Предел записей discovery в одном инструменте: длинный worker не растёт.
_MAX_DISCOVERY_CACHE_ENTRIES = 16

#: Ключ discovery: пользователь, сервер, ревизия, схема, URL, run и digest ключа.
type _DiscoveryKey = tuple[str, str, str, str, str, str, str, str]


def user_server_alias(server_name: str) -> str:
    """Имя сервера в namespace инструментов модели."""
    return f'{_USER_PREFIX}{server_name}'


def build_user_mcp_tools(
    *,
    exposed: list[ExposedMCPTool],
    secrets: UserSecretsService | None = None,
    audit: MCPAuditPort | None = None,
    grant_check: Callable[[str, str, str], Awaitable[bool]] | None = None,
    timeout_sec: float | None = None,
    result_store: MCPResultStore | None = None,
) -> tuple[StructuredTool, ...]:
    """Собрать инструменты из подтверждённого снимка каталога.

    Args:
        exposed: Подтверждённые инструменты активных серверов.
        secrets: Secret Vault service; в worker-контексте токен всё равно
            разрешается по `secret_refs` текущего запуска.
        audit: Durable-аудит вызовов (best-effort).
        grant_check: Повторная проверка «сервер активен + инструмент подтверждён».
        timeout_sec: Таймаут discovery и вызова; при `None` берётся
            `MCPConfig.user_timeout_sec` (единый дефолт конфигурации MCP).
        result_store: Ограниченное process-local хранилище больших read-only
            результатов MCP (передаётся парой с `read_mcp_result_slice`).
    """
    effective_timeout = MCPConfig().user_timeout_sec if timeout_sec is None else timeout_sec
    return tuple(
        _make_user_tool(
            item,
            secrets=secrets,
            audit=audit,
            grant_check=grant_check,
            timeout_sec=effective_timeout,
            result_store=result_store,
        )
        for item in exposed
    )


def _make_user_tool(  # noqa: C901, PLR0915 - сборка одного инструмента с проверками
    item: ExposedMCPTool,
    *,
    secrets: UserSecretsService | None,
    audit: MCPAuditPort | None,
    grant_check: Callable[[str, str, str], Awaitable[bool]] | None,
    timeout_sec: float,
    result_store: MCPResultStore | None,
) -> StructuredTool:
    """Один инструмент с проверкой прав, ключа из Vault и схемы на каждом вызове."""
    server_name = user_server_alias(item.server_name)
    tool_name = str(item.tool.name)
    risk = str(getattr(item.tool, 'risk', 'write'))
    is_write = risk in _WRITE_RISKS
    spec = MCPToolSpec(
        name=tool_name,
        description=str(getattr(item.tool, 'description', '') or ''),
        input_schema=dict(getattr(item.tool, 'input_schema', {}) or {}),
    )
    expected_hash = str(getattr(item.tool, 'schema_hash', '') or '')
    discovery_cache: dict[_DiscoveryKey, tuple[float, MCPToolSpec]] = {}

    async def _invoke(config: RunnableConfig, **kwargs: Any) -> str:  # noqa: C901, PLR0911, PLR0912, PLR0915 - явные ветки отказа
        digest = _args_digest(kwargs)
        allowed = await _grant_allowed(grant_check, item, tool_name)
        if allowed is False:
            await _audit(audit, item, tool_name, status='denied', code=REASON_NOT_ACTIVE, digest=digest)
            return mcp_error_envelope(
                'denied',
                'Инструмент отозван или сервер выключен. Обновите каталог в разделе MCP.',
                retryable=False,
            )
        if allowed is None:
            await _audit(audit, item, tool_name, status='error', code=REASON_EXECUTOR_UNAVAILABLE, digest=digest)
            # Повтор относится к проверке прав, а не к вызову: side effect ещё не начат.
            return mcp_error_envelope(
                'unavailable',
                'Не удалось проверить права на MCP-инструмент. Продолжай без него.',
                retryable=True,
            )
        run_id = current_run_id()
        try:
            token_value = await resolve_egress_secret(
                user_id=item.user_id,
                scope=SecretScope.USER_MCP,
                binding_key=mcp_server_binding_key(item.server_id),
                target_url=item.url,
                service=secrets,
            )
        except SecretEgressViolationError as exc:
            _log.warning(
                'MCP: egress токена сервера запрещён',
                extra={'server_id': item.server_id, 'error_type': type(exc).__name__},
            )
            await _audit(audit, item, tool_name, status='denied', code=REASON_AUTHORIZATION_REQUIRED, digest=digest)
            return mcp_error_envelope(
                'authorization_required',
                'Ключ MCP-сервера не разрешён для этого адреса.',
                retryable=False,
            )
        except (SecretVaultError, ValueError) as exc:
            _log.warning(
                'MCP: ключ сервера недоступен',
                extra={'server_id': item.server_id, 'error_type': type(exc).__name__},
            )
            await _audit(audit, item, tool_name, status='denied', code=REASON_AUTHORIZATION_REQUIRED, digest=digest)
            return mcp_error_envelope(
                'authorization_required',
                'Ключ MCP-сервера недоступен для этого запуска. Откройте раздел MCP и введите ключ заново.',
                retryable=False,
            )
        token = token_value.reveal()
        register_current_secret(token)
        redactor = SecretRedactor([token])
        client_config = MCPConfig(
            enabled=True,
            servers=(
                MCPServerConfig(
                    name=server_name,
                    transport='http',
                    url=item.url,
                    allow_remote=True,
                    timeout_sec=timeout_sec,
                    allowed_tools=(tool_name,),
                ),
            ),
        )
        token_digest = hashlib.sha256(token.encode('utf-8')).hexdigest()[:16]
        discovery_key: _DiscoveryKey = (
            run_id or '',
            item.user_id,
            item.server_id,
            str(item.server_revision),
            str(item.url),
            tool_name,
            expected_hash,
            token_digest,
        )
        manager = MCPClientManager(
            client_config,
            token=token,
            token_allowed_hosts=None,
            redactor=redactor,
            max_stored_bytes=result_store.max_artifact_bytes if result_store is not None else None,
        )
        try:
            live = _cached_discovery(discovery_cache, discovery_key)
            from_cache = live is not None
            if live is None:
                try:
                    live = await _live_spec(manager, server_name, tool_name)
                except SecretEgressViolationError as exc:
                    _log.warning(
                        'MCP: egress при вызове инструмента запрещён',
                        extra={'server_id': item.server_id, 'error_type': type(exc).__name__},
                    )
                    await _audit(
                        audit, item, tool_name, status='denied', code=REASON_AUTHORIZATION_REQUIRED, digest=digest
                    )
                    return mcp_error_envelope(
                        'authorization_required',
                        'Ключ MCP-сервера не разрешён для этого адреса.',
                        retryable=False,
                    )
                except MCPCallError as exc:
                    _log.warning(
                        'MCP-сервер пользователя недоступен',
                        extra={'server_id': item.server_id, 'error_type': type(exc).__name__, 'code': exc.code},
                    )
                    if exc.code in {'invalid_argument', 'mcp_error', 'input_required'}:
                        await _audit(audit, item, tool_name, status='error', code=REASON_MCP_ERROR, digest=digest)
                        return mcp_error_envelope(
                            exc.code,
                            mcp_call_error_message(exc.code),
                            retryable=False,
                            impact=exc.impact,
                        )
                    await _audit(
                        audit, item, tool_name, status='error', code=REASON_EXECUTOR_UNAVAILABLE, digest=digest
                    )
                    # Discovery читает каталог и не исполняет инструмент: повтор не
                    # повторяет запись, даже если инструмент объявлен write/destructive.
                    return mcp_error_envelope(
                        'unavailable',
                        mcp_call_error_message('unavailable'),
                        retryable=exc.retryable,
                    )
                except Exception as exc:  # noqa: BLE001 - MCP-сбой не должен ронять граф
                    _log.warning(
                        'MCP-сервер пользователя недоступен',
                        extra={'server_id': item.server_id, 'error_type': type(exc).__name__},
                    )
                    await _audit(
                        audit, item, tool_name, status='error', code=REASON_EXECUTOR_UNAVAILABLE, digest=digest
                    )
                    # Discovery читает каталог и не исполняет инструмент: повтор не
                    # повторяет запись, даже если инструмент объявлен write/destructive.
                    return mcp_error_envelope(
                        'unavailable',
                        'MCP-сервер временно недоступен. Продолжай без этого инструмента или повтори позже.',
                        retryable=True,
                    )
            if live is None:
                await _audit(audit, item, tool_name, status='denied', code=REASON_TOOL_NOT_FOUND, digest=digest)
                return mcp_error_envelope(
                    'tool_not_found',
                    'Инструмент больше не объявлен MCP-сервером. Обновите каталог в разделе MCP.',
                    retryable=False,
                )
            if expected_hash and canonical_schema_hash(dict(live.input_schema)) != expected_hash:
                discovery_cache.pop(discovery_key, None)
                await _audit(
                    audit,
                    item,
                    tool_name,
                    status='denied',
                    code=REASON_SCHEMA_VERSION_MISMATCH,
                    digest=digest,
                )
                return mcp_error_envelope(
                    'schema_version_mismatch',
                    'Схема инструмента изменилась после подтверждения. Обновите и подтвердите его заново.',
                    retryable=False,
                )
            if not from_cache:
                _store_discovery(discovery_cache, discovery_key, live)
            try:
                result = await asyncio.wait_for(
                    manager.call_tool(server_name, tool_name, kwargs),
                    timeout=timeout_sec + _OUTER_TIMEOUT_GRACE_SEC,
                )
            except TimeoutError:
                discovery_cache.pop(discovery_key, None)
                # Внешний таймаут: клиент не сообщил, начался ли вызов, поэтому
                # считаем исход неизвестным для write и повторяемым для read.
                if is_write:
                    await _audit(audit, item, tool_name, status='error', code=REASON_UNKNOWN_OUTCOME, digest=digest)
                    return mcp_error_envelope(
                        'unknown_outcome',
                        'MCP-сервер не ответил вовремя: результат записи неизвестен.',
                        retryable=False,
                        impact='high',
                    )
                await _audit(audit, item, tool_name, status='error', code=REASON_EXECUTOR_UNAVAILABLE, digest=digest)
                return mcp_error_envelope(
                    'unavailable',
                    'MCP-сервер не ответил вовремя. Продолжай без этого инструмента.',
                    retryable=True,
                )
            except SecretEgressViolationError as exc:
                discovery_cache.pop(discovery_key, None)
                _log.warning(
                    'MCP: egress при вызове инструмента запрещён',
                    extra={'server_id': item.server_id, 'error_type': type(exc).__name__},
                )
                await _audit(audit, item, tool_name, status='denied', code=REASON_AUTHORIZATION_REQUIRED, digest=digest)
                return mcp_error_envelope(
                    'authorization_required',
                    'Ключ MCP-сервера не разрешён для этого адреса.',
                    retryable=False,
                )
            except MCPCallError as exc:
                discovery_cache.pop(discovery_key, None)
                _log.warning(
                    'вызов MCP-инструмента пользователя завершился ошибкой',
                    extra={'server_id': item.server_id, 'error_type': type(exc).__name__, 'code': exc.code},
                )
                if exc.code == 'unavailable' and is_write and exc.started:
                    await _audit(audit, item, tool_name, status='error', code=REASON_UNKNOWN_OUTCOME, digest=digest)
                    return mcp_error_envelope(
                        'unknown_outcome',
                        'MCP-сервер не подтвердил результат записи: повтор требует проверки состояния.',
                        retryable=False,
                        impact='high',
                    )
                if exc.code in {'invalid_argument', 'mcp_error', 'input_required'}:
                    await _audit(audit, item, tool_name, status='error', code=REASON_MCP_ERROR, digest=digest)
                    return mcp_error_envelope(
                        exc.code,
                        mcp_call_error_message(exc.code),
                        retryable=False,
                        impact=exc.impact,
                    )
                await _audit(audit, item, tool_name, status='error', code=REASON_EXECUTOR_UNAVAILABLE, digest=digest)
                return mcp_error_envelope(
                    'unavailable',
                    mcp_call_error_message('unavailable'),
                    retryable=exc.retryable,
                    impact=exc.impact,
                )
            except MCPTimeoutError as exc:
                discovery_cache.pop(discovery_key, None)
                # Таймаут до старта безопасно повторить; после старта исход
                # write-вызова неизвестен и повтор без подтверждения запрещён.
                if exc.started and is_write:
                    await _audit(audit, item, tool_name, status='error', code=REASON_UNKNOWN_OUTCOME, digest=digest)
                    return mcp_error_envelope(
                        'unknown_outcome',
                        'MCP-сервер не ответил вовремя: результат записи неизвестен.',
                        retryable=False,
                        impact='high',
                    )
                code = REASON_EXECUTOR_UNAVAILABLE if exc.started else REASON_MCP_ERROR
                await _audit(audit, item, tool_name, status='error', code=code, digest=digest)
                return mcp_error_envelope(
                    'unavailable',
                    'MCP-сервер не ответил вовремя. Продолжай без этого инструмента или повтори позже.',
                    retryable=True,
                )
            except Exception as exc:  # noqa: BLE001 - MCP-сбой не должен ронять граф
                discovery_cache.pop(discovery_key, None)
                _log.warning(
                    'вызов MCP-инструмента пользователя завершился ошибкой',
                    extra={'server_id': item.server_id, 'error_type': type(exc).__name__},
                )
                if is_write:
                    # Транспортный сбой не доказывает, что запись не выполнилась:
                    # для write/destructive повтор без сверки запрещён.
                    await _audit(audit, item, tool_name, status='error', code=REASON_UNKNOWN_OUTCOME, digest=digest)
                    return mcp_error_envelope(
                        'unknown_outcome',
                        'MCP-сервер не подтвердил результат записи: повтор требует проверки состояния.',
                        retryable=False,
                        impact='high',
                    )
                await _audit(audit, item, tool_name, status='error', code=REASON_EXECUTOR_UNAVAILABLE, digest=digest)
                return mcp_error_envelope(
                    'unavailable',
                    'MCP-сервер временно недоступен. Продолжай без этого инструмента или повтори позже.',
                    retryable=True,
                )
        finally:
            try:
                await manager.aclose()
            except Exception as exc:  # noqa: BLE001 - закрытие клиента не должно отменять результат
                _log.warning(
                    'не удалось закрыть MCP-клиент',
                    extra={'server_id': item.server_id, 'error_type': type(exc).__name__},
                )
        if result.is_error:
            await _audit(audit, item, tool_name, status='error', code=REASON_MCP_ERROR, digest=digest)
        else:
            await _audit(audit, item, tool_name, status='ok', code=REASON_OK, digest=digest)
        redacted_result = _redact_call_result(result, redactor)
        scope = (
            resolve_active_run_scope(config, expected_owner=item.user_id)
            if result_store is not None and not is_write
            else None
        )
        envelope = mcp_result_envelope(
            server_name,
            tool_name,
            redacted_result,
            is_write=is_write,
            result_store=result_store,
            scope=scope,
        )
        return redact_current_secrets(redactor.redact(envelope))

    return StructuredTool.from_function(
        coroutine=_invoke,
        name=tool_alias(server_name, tool_name),
        description=tool_description(server_name, spec),
        args_schema=sanitized_tool_schema(spec.input_schema),
        metadata=mcp_tool_metadata(server_name),
    )


def _redact_structured_value(value: Any, redactor: SecretRedactor) -> Any:
    """Рекурсивно затереть известные секреты в structured-ответе до сохранения."""
    if isinstance(value, str):
        return redact_current_secrets(redactor.redact(value))
    if isinstance(value, dict):
        return {
            redact_current_secrets(redactor.redact(str(k))): _redact_structured_value(v, redactor)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact_structured_value(item, redactor) for item in value]
    return value


def _redact_call_result(result: MCPCallResult, redactor: SecretRedactor) -> MCPCallResult:
    """Отредактировать все текстовые поля результата MCP до записи в `MCPResultStore`."""
    redacted_text = redact_current_secrets(redactor.redact(result.text))
    redacted_full = redact_current_secrets(redactor.redact(result.full_text)) if result.full_text is not None else None
    redacted_structured = (
        _redact_structured_value(result.structured, redactor) if result.structured is not None else None
    )
    return MCPCallResult(
        text=redacted_text,
        is_error=result.is_error,
        structured=redacted_structured,
        full_text=redacted_full,
        full_text_truncated=result.full_text_truncated,
        content_kind=result.content_kind,
    )


async def _grant_allowed(
    grant_check: Callable[[str, str, str], Awaitable[bool]] | None,
    item: ExposedMCPTool,
    tool_name: str,
) -> bool | None:
    """Проверить актуальность гранта; `None` — проверка не удалась (fail closed)."""
    if grant_check is None:
        return True
    try:
        return bool(await grant_check(item.user_id, item.server_id, tool_name))
    except Exception as exc:  # noqa: BLE001 - неизвестное состояние прав трактуем как отказ
        _log.warning(
            'не удалось проверить грант MCP-инструмента',
            extra={'server_id': item.server_id, 'error_type': type(exc).__name__},
        )
        return None


async def _audit(
    audit: MCPAuditPort | None,
    item: ExposedMCPTool,
    tool_name: str,
    *,
    status: str,
    code: str,
    digest: str,
) -> None:
    """Записать событие вызова, не ломая сам вызов."""
    if audit is None:
        return
    try:
        await audit.record(
            user_id=item.user_id,
            server_id=item.server_id,
            tool_name=tool_name,
            status=status,
            reason_code=code,
            args_digest=digest,
            now=datetime.now(tz=UTC),
        )
    except Exception as exc:  # noqa: BLE001 - аудит не должен блокировать действие
        _log.warning('не удалось записать аудит MCP', extra={'error_type': type(exc).__name__})


def _args_digest(arguments: Mapping[str, Any]) -> str:
    """Короткий digest аргументов: содержимое в аудит не пишется."""
    canonical = json.dumps(arguments, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:16]


async def _live_spec(manager: MCPClientManager, server: str, tool: str) -> MCPToolSpec | None:
    """Найти живое описание инструмента на сервере."""
    specs = await manager.list_tools(server)
    for spec in specs:
        if spec.name == tool:
            return spec
    return None


def _cached_discovery(
    cache: dict[_DiscoveryKey, tuple[float, MCPToolSpec]],
    key: _DiscoveryKey,
) -> MCPToolSpec | None:
    """Вернуть подтверждённое discovery из TTL-кэша, иначе `None`."""
    entry = cache.get(key)
    if entry is None:
        return None
    expires_at, spec = entry
    if expires_at <= time.monotonic():
        cache.pop(key, None)
        return None
    return spec


def _store_discovery(
    cache: dict[_DiscoveryKey, tuple[float, MCPToolSpec]],
    key: _DiscoveryKey,
    spec: MCPToolSpec,
) -> None:
    """Запомнить проверенное discovery, вытесняя истёкшие и лишние записи."""
    now = time.monotonic()
    for stale in [candidate for candidate, (expires_at, _) in cache.items() if expires_at <= now]:
        cache.pop(stale, None)
    cache[key] = (now + _DISCOVERY_CACHE_TTL_SEC, spec)
    while len(cache) > _MAX_DISCOVERY_CACHE_ENTRIES:
        oldest = min(cache, key=lambda candidate: cache[candidate][0])
        cache.pop(oldest, None)
