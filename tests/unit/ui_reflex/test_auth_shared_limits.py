"""Границы длины токена в UI-барьерах берутся из прикладного сервиса."""

from __future__ import annotations

from src.application.identity.api_tokens import MAX_API_TOKEN_LENGTH, MIN_API_TOKEN_LENGTH
from src.ui_reflex.auth import bearer, http


def test_auth_token_length_bounds_have_single_application_source() -> None:
    """Bearer-барьер и cookie-парсер используют те же константы, что прикладной слой."""
    assert bearer._MIN_TOKEN_LENGTH is MIN_API_TOKEN_LENGTH
    assert bearer._MAX_TOKEN_LENGTH is MAX_API_TOKEN_LENGTH
    assert http._MIN_TOKEN_LEN is MIN_API_TOKEN_LENGTH
    assert http._MAX_TOKEN_LEN is MAX_API_TOKEN_LENGTH
