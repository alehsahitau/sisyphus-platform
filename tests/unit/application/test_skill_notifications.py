"""Уведомления о предложениях скиллов: виды, артефакт и детерминированные id."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from tests.support.storage.notifications_store import InMemoryNotificationRepository

from src.application.notifications.service import NotificationPolicy, NotificationService
from src.domain.notification import Notification, NotificationArtifactType, NotificationKind

_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)


def _service(store: InMemoryNotificationRepository) -> NotificationService:
    counter = iter(range(1, 1000))
    return NotificationService(
        store=store,
        policy=NotificationPolicy(enabled=True),
        clock=lambda: _NOW,
        id_factory=lambda: f'ntf_{next(counter)}',
    )


@pytest.mark.parametrize(
    ('kind', 'prefix'),
    [
        (NotificationKind.SKILL_PROPOSAL_READY, 'skill-proposal-'),
        (NotificationKind.SKILL_AUTO_APPLIED, 'skill-auto-applied-'),
    ],
)
async def test_skill_notifications_have_artifact_and_deterministic_ids(
    kind: NotificationKind,
    prefix: str,
) -> None:
    """Виды ведут к skill_proposal и идемпотентны по proposal_id."""
    store = InMemoryNotificationRepository()
    service = _service(store)

    first = await service.publish(user_id='user-a', kind=kind, artifact_id='prop-1')
    second = await service.publish(user_id='user-a', kind=kind, artifact_id='prop-1')

    assert first is not None
    assert second is not None
    assert first.artifact_type is NotificationArtifactType.SKILL_PROPOSAL
    assert first.artifact_id == 'prop-1'
    assert first.notification_id == f'{prefix}prop-1'
    assert second.notification_id == first.notification_id
    page = await store.list_for_user(user_id='user-a', limit=10)
    assert len(page) == 1
    assert page[0].kind is kind


def test_skill_notification_does_not_accept_foreign_artifact() -> None:
    """Вид уведомления нельзя оторвать от закреплённого типа артефакта."""
    base = Notification(
        notification_id='skill-proposal-1',
        user_id='user-a',
        kind=NotificationKind.SKILL_PROPOSAL_READY,
        artifact_type=NotificationArtifactType.SKILL_PROPOSAL,
        artifact_id='1',
        created_at=_NOW,
    )
    with pytest.raises(ValueError, match='ведёт к'):
        replace(base, artifact_type=NotificationArtifactType.MEMORY_REVISION)
