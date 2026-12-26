"""In-memory репозиторий Secret Vault для unit/contract-контура."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from datetime import datetime

    from src.application.secrets.ports import UserSecretRecord
    from src.domain.secrets_vault import SecretScope

__all__ = ['InMemoryUserSecretRepository']


class InMemoryUserSecretRepository:
    """Owner-scoped подобие `app.user_secrets` с уникальностью активной привязки."""

    def __init__(self) -> None:
        self.records: dict[tuple[str, str], UserSecretRecord] = {}
        self._revoked: list[UserSecretRecord] = []

    def _active_binding(
        self,
        user_id: str,
        scope: SecretScope,
        binding_key: str,
    ) -> UserSecretRecord | None:
        for record in self.records.values():
            if (
                record.user_id == user_id
                and record.scope is scope
                and record.binding_key == binding_key
                and record.revoked_at is None
            ):
                return record
        return None

    async def list_for_user(self, *, user_id: str, include_revoked: bool = False) -> list[UserSecretRecord]:
        values = list(self.records.values()) + list(self._revoked)
        selected = [
            record for record in values if record.user_id == user_id and (include_revoked or record.revoked_at is None)
        ]
        return sorted(selected, key=lambda item: (item.updated_at, item.secret_id), reverse=True)

    async def get(self, *, user_id: str, secret_id: str) -> UserSecretRecord | None:
        record = self.records.get((user_id, secret_id))
        if record is not None:
            return record
        for item in self._revoked:
            if item.user_id == user_id and item.secret_id == secret_id:
                return item
        return None

    async def get_active_by_binding(
        self,
        *,
        user_id: str,
        scope: SecretScope,
        binding_key: str,
    ) -> UserSecretRecord | None:
        return self._active_binding(user_id, scope, binding_key)

    async def upsert(self, record: UserSecretRecord) -> UserSecretRecord:
        existing = self._active_binding(record.user_id, record.scope, record.binding_key)
        if existing is not None and existing.secret_id != record.secret_id:
            stored = replace(
                existing,
                display_hint=record.display_hint,
                sealed=record.sealed,
                allowed_hosts=record.allowed_hosts,
                updated_at=record.updated_at,
                last_used_at=record.last_used_at or existing.last_used_at,
            )
            self.records[(record.user_id, existing.secret_id)] = stored
            return stored
        self.records[(record.user_id, record.secret_id)] = record
        return record

    async def revoke(self, *, user_id: str, secret_id: str, revoked_at: datetime) -> bool:
        record = self.records.pop((user_id, secret_id), None)
        if record is None or record.revoked_at is not None:
            return False
        revoked = replace(record, revoked_at=revoked_at, updated_at=revoked_at)
        self._revoked.append(revoked)
        return True

    async def touch(self, *, user_id: str, secret_id: str, used_at: datetime) -> None:
        record = self.records.get((user_id, secret_id))
        if record is not None and record.revoked_at is None:
            self.records[(user_id, secret_id)] = replace(record, last_used_at=used_at)
