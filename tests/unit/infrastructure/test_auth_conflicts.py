"""Классификация конфликтов `app.users` при создании аккаунта."""

from __future__ import annotations

import pytest

from src.infrastructure.persistence.identity.auth_postgres import conflict_from_constraint


@pytest.mark.parametrize(
    ('constraint', 'expected'),
    [
        ('users_username_uniq', 'username'),
        ('users_email_uniq', 'email'),
        ('users_pkey', 'user_id'),
        ('users_locale_check', 'unknown'),
        (None, 'unknown'),
    ],
)
def test_conflict_is_classified_by_constraint_name(constraint: str | None, expected: str) -> None:
    """Любой `UniqueViolation` не считается email-конфликтом: причина — из констрейнта."""
    assert conflict_from_constraint(constraint) == expected
