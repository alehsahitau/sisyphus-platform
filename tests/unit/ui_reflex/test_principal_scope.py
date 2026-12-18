"""Контракт ключа ASGI scope проверенного principal."""

from __future__ import annotations

from src.ui_reflex.api.auth import PRINCIPAL_SCOPE_KEY as API_AUTH_PRINCIPAL_KEY
from src.ui_reflex.auth.bearer import API_PRINCIPAL_KEY
from src.ui_reflex.auth.principal_scope import API_PRINCIPAL_KEY as CANONICAL_API_PRINCIPAL_KEY, PRINCIPAL_SCOPE_KEY


def test_principal_scope_key_has_single_namespaced_value() -> None:
    """Оба публичных имени указывают на один namespaced-ключ."""
    assert PRINCIPAL_SCOPE_KEY == 'sisyphus.api_principal'
    assert CANONICAL_API_PRINCIPAL_KEY == PRINCIPAL_SCOPE_KEY


def test_auth_modules_reexport_canonical_principal_key() -> None:
    """Cookie- и Bearer-барьеры используют тот же объект ключа, а не копию."""
    assert API_AUTH_PRINCIPAL_KEY is PRINCIPAL_SCOPE_KEY
    assert API_PRINCIPAL_KEY is PRINCIPAL_SCOPE_KEY
