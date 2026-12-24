"""Удаление данных пользователя: весь аккаунт.

Требования privacy-контура: удаление инициирует только владелец, операция
идемпотентна, а запись во внешний реестр удалений обязательна до мутаций.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from src.application.errors import DeletionLedgerError, DeletionUnavailableError, ForbiddenError
from src.domain.user_storage import legacy_user_object_prefix, user_object_prefix

if TYPE_CHECKING:
    from typing import Protocol

    from src.application.identity.ports import AccountDataPort, DeletionLedgerPort
    from src.application.mcp.ports import MCPCredentialStorePort
    from src.application.shared.ports import AgentRuntimeCachePort
    from src.domain.ports.contracts import ObjectStorePort

    class WorkspaceCleanupPort(Protocol):
        """Удаление материализованных sandbox-workspace-ов пользователя."""

        async def delete_user_workspaces(self, user_id: str) -> int: ...


__all__ = ['DeleteAccountUseCase']

_log = logging.getLogger(__name__)


class DeleteAccountUseCase:
    """Удалить все данные аккаунта (идемпотентно)."""

    def __init__(
        self,
        *,
        account_data: AccountDataPort,
        ledger: DeletionLedgerPort,
        runtime_cache: AgentRuntimeCachePort | None = None,
        credentials: MCPCredentialStorePort | None = None,
        objects: ObjectStorePort | None = None,
        workspaces: WorkspaceCleanupPort | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            account_data: Удаление прикладных данных владельца.
            ledger: Внешний реестр удалений вне восстанавливаемого окна БД.
                Запись в него обязательна до удаления данных.
            runtime_cache: Кэш графов; после удаления он не должен хранить
                пользователя с доступом к внешним инструментам.
            credentials: Сессионные ключи MCP, привязанные к аккаунту.
            objects: Внешнее объектное хранилище; после удаления строк объекты
                аккаунта удаляются по префиксу (сбой не отменяет удаление).
            workspaces: Материализованные sandbox-workspace-ы; удаляются
                best-effort после основных данных.
        """
        self._account_data = account_data
        self._ledger = ledger
        self._runtime_cache = runtime_cache
        self._credentials = credentials
        self._objects = objects
        self._workspaces = workspaces

    async def execute(self, *, user_id: str, actor_user_id: str) -> None:
        """Удалить данные владельца и связанное runtime-состояние.

        Сначала фиксируется запись во внешнем реестре удалений, затем данные
        удаляются в PostgreSQL. Такой порядок позволяет после restore бэкапа
        или PITR повторить удаление по реестру. Сбой очистки кэша или ключей
        не отменяет удаление и не должен выглядеть как неуспех сценария.

        Raises:
            ForbiddenError: Если действует не владелец аккаунта.
            DeletionUnavailableError: Если удаление не опирается на durable-хранилище.
            DeletionLedgerError: Если реестр удалений не подтвердил запись;
                данные в этом случае не удаляются.
        """
        if user_id != actor_user_id:
            _log.warning(
                'удаление аккаунта отклонено: действует не владелец',
                extra={'actor_user_id': actor_user_id, 'owner_user_id': user_id},
            )
            raise ForbiddenError('Удалить аккаунт может только его владелец.')
        if not self._account_data.durable:
            _log.warning(
                'удаление аккаунта отклонено: нет durable-хранилища',
                extra={'user_id': user_id, 'reason': 'durable_unavailable'},
            )
            raise DeletionUnavailableError(
                'Удаление доступно только с PostgreSQL: без него данные остаются в памяти процесса.'
            )
        # Fail-closed: реестр вне восстанавливаемого окна обязан подтвердить
        # запись до удаления. Иначе restore вернёт PII, а replay её не найдёт.
        try:
            await self._ledger.append(user_id=user_id, deleted_at=datetime.now(tz=UTC))
        except Exception as exc:
            _log.error(
                'реестр удалений недоступен: удаление аккаунта не выполнено',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            if isinstance(exc, DeletionLedgerError):
                raise
            raise DeletionLedgerError(
                'Реестр удалений недоступен: удаление аккаунта не выполнено.',
                details={'reason': 'ledger_append_failed'},
            ) from exc
        await self._account_data.delete_user_data(user_id=user_id)
        if self._runtime_cache is not None:
            try:
                self._runtime_cache.invalidate(user_id)
            except Exception as exc:  # noqa: BLE001 - данные аккаунта уже удалены
                _log.error(
                    'кэш графов удалённого аккаунта не сброшен',
                    extra={'user_id': user_id, 'error_type': type(exc).__name__},
                    exc_info=True,
                )
        if self._credentials is not None:
            try:
                await self._credentials.clear_user(user_id)
            except Exception as exc:  # noqa: BLE001 - данные аккаунта уже удалены
                _log.error(
                    'сессионные ключи удалённого аккаунта не очищены',
                    extra={'user_id': user_id, 'error_type': type(exc).__name__},
                    exc_info=True,
                )
        await self._clear_objects(user_id)
        await self._clear_workspaces(user_id)
        _log.info('данные аккаунта удалены', extra={'user_id': user_id})

    async def _clear_workspaces(self, user_id: str) -> None:
        """Удалить sandbox-workspace-ы аккаунта (best-effort после удаления данных)."""
        if self._workspaces is None:
            return
        try:
            removed = await self._workspaces.delete_user_workspaces(user_id)
        except Exception as exc:  # noqa: BLE001 - данные аккаунта уже удалены
            _log.error(
                'sandbox-workspace удалённого аккаунта не очищены',
                extra={'user_id': user_id, 'error_type': type(exc).__name__},
                exc_info=True,
            )
            return
        if removed:
            _log.info('sandbox-workspace удалённого аккаунта очищены', extra={'user_id': user_id, 'count': removed})

    async def _clear_objects(self, user_id: str) -> None:
        """Удалить S3-объекты аккаунта по `users/<id>/` и legacy `documents/<id>/` (best-effort).

        Строки уже удалены, поэтому сбой объектного хранилища не отменяет
        сценарий: остаток охватывает memory/skills/inbox/input/staging и не
        восстанавливает доступ. Ошибка логируется и повторяется очисткой.
        """
        if self._objects is None:
            return
        total_removed = 0
        for prefix in (user_object_prefix(user_id), legacy_user_object_prefix(user_id)):
            try:
                removed = await self._objects.delete_prefix(prefix=prefix)
            except Exception as exc:  # noqa: BLE001 - данные аккаунта уже удалены
                _log.error(
                    'объекты удалённого аккаунта не очищены',
                    extra={'user_id': user_id, 'error_type': type(exc).__name__},
                    exc_info=True,
                )
                continue
            total_removed += removed
        if total_removed:
            _log.info('объекты удалённого аккаунта очищены', extra={'user_id': user_id, 'count': total_removed})
