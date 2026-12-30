"""Сервис уведомлений: публикация событий и отметки прочтения.

Владелец записи приходит из проверенного principal; сервис не принимает
`user_id` от модели или клиента. Пока подсистема выключена флагом, публикация
ничего не пишет, а чтение возвращает пустой результат — выключение не требует
миграции и не оставляет «тихих» записей.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from src.application.errors import InvalidCommandError
from src.domain.notification import Notification, NotificationKind, artifact_for

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.notifications.ports import NotificationStorePort

__all__ = ['NotificationPolicy', 'NotificationService']

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class NotificationPolicy:
    """Флаг подсистемы уведомлений.

    Attributes:
        enabled: Включены ли запись, чтение и счётчик.
    """

    enabled: bool = False


def _require_user(user_id: str) -> str:
    """Проверить непустой идентификатор владельца."""
    if not isinstance(user_id, str) or not user_id.strip():
        raise InvalidCommandError('Не указан пользователь уведомлений.')
    return user_id.strip()


class NotificationService:
    """Публикация уведомлений и изменение их состояния прочтения."""

    def __init__(
        self,
        *,
        store: NotificationStorePort,
        policy: NotificationPolicy,
        clock: Callable[[], datetime] | None = None,
        id_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сервис.

        Args:
            store: Хранилище уведомлений.
            policy: Флаг подсистемы.
            clock: Источник времени.
            id_factory: Генератор идентификатора записи.
        """
        self._store = store
        self._policy = policy
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._id_factory = id_factory or (lambda: f'ntf_{uuid4().hex}')

    @property
    def enabled(self) -> bool:
        """Включена ли подсистема уведомлений."""
        return self._policy.enabled

    async def publish(
        self,
        *,
        user_id: str,
        kind: NotificationKind,
        artifact_id: str,
        notification_id: str | None = None,
    ) -> Notification | None:
        """Создать уведомление о значимом событии.

        Args:
            user_id: Владелец из проверенного principal.
            kind: Вид события; тип артефакта выводится из него, а не из клиента.
            artifact_id: Идентификатор цели, артефакта или триггера.
            notification_id: Явный детерминированный id для идемпотентного
                повтора (триггеры передают id по срабатыванию/дню).

        Returns:
            Созданная запись либо `None`, если подсистема выключена.

        Raises:
            InvalidCommandError: Если владелец или артефакт не указаны.
        """
        actor = _require_user(user_id)
        artifact = str(artifact_id or '').strip()
        if not artifact:
            raise InvalidCommandError('Не указан артефакт уведомления.')
        if not self._policy.enabled:
            return None
        explicit_id = str(notification_id or '').strip()
        if explicit_id:
            resolved_id = explicit_id
        elif kind is NotificationKind.MEMORY_UPDATED:
            resolved_id = f'memory-revision-{artifact}'
        elif kind is NotificationKind.SKILL_PROPOSAL_READY:
            resolved_id = f'skill-proposal-{artifact}'
        elif kind is NotificationKind.SKILL_AUTO_APPLIED:
            resolved_id = f'skill-auto-applied-{artifact}'
        elif kind is NotificationKind.SUBAGENT_TASK_READY:
            resolved_id = f'subagent-task-ready-{artifact}'
        else:
            resolved_id = self._id_factory()
        notification_id = resolved_id
        notification = Notification(
            notification_id=notification_id,
            user_id=actor,
            kind=kind,
            artifact_type=artifact_for(kind),
            artifact_id=artifact,
            created_at=self._clock(),
        )
        created = await self._store.create(notification)
        _log.info(
            'уведомление создано',
            extra={
                'user_id': created.user_id,
                'notification_id': created.notification_id,
                'kind': created.kind.value,
                'artifact_type': created.artifact_type.value,
            },
        )
        return created

    async def mark_read(self, *, user_id: str, notification_id: str) -> bool:
        """Отметить уведомление прочитанным.

        Обновляет запись владельца; при выключенной подсистеме ничего не меняет.

        Returns:
            `True`, если запись владельца существует; повтор безопасен.

        Raises:
            InvalidCommandError: Если владелец или уведомление не указаны.
        """
        actor = _require_user(user_id)
        target = str(notification_id or '').strip()
        if not target:
            raise InvalidCommandError('Не указано уведомление.')
        if not self._policy.enabled:
            return False
        return await self._store.mark_read(user_id=actor, notification_id=target, now=self._clock())

    async def mark_all_read(self, *, user_id: str) -> int:
        """Отметить все непрочитанные записи владельца и вернуть их число.

        Обновляет только записи владельца; при выключенной подсистеме ничего
        не меняет.

        Raises:
            InvalidCommandError: Если владелец не указан.
        """
        actor = _require_user(user_id)
        if not self._policy.enabled:
            return 0
        return await self._store.mark_all_read(user_id=actor, now=self._clock())
