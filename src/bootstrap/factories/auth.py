"""Сборка auth- и identity-сервисов: throttle, сессии, пароли и CLI-токены."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from src.application.identity.api_tokens import (
    ApiTokenAuthService,
    CreateApiTokenUseCase,
    ListApiTokensQuery,
    RevokeApiTokenUseCase,
)
from src.application.identity.auth import SessionAuthService
from src.application.identity.lifecycle import DisableUserUseCase
from src.application.identity.password_reset import RequestPasswordResetUseCase, ResetPasswordUseCase
from src.application.identity.registration import RegisterUserUseCase
from src.application.identity.user_locale import SetLocaleUseCase
from src.application.identity.user_palette import SetPaletteUseCase
from src.infrastructure.config.app_config import detect_profile
from src.infrastructure.config.registration import registration_enabled
from src.infrastructure.config.ui import UiConfig
from src.infrastructure.mail import build_password_reset_mailer
from src.infrastructure.security import InMemoryLoginThrottle

if TYPE_CHECKING:
    from src.application.identity.ports import (
        ApiTokenStorePort,
        PasswordResetStorePort,
        SessionStorePort,
        UserCredentialPort,
        UserLocalePort,
        UserLookupPort,
        UserPalettePort,
        UserRegistrationPort,
    )

    class _IdentityUserRepository(
        UserCredentialPort,
        UserLocalePort,
        UserLookupPort,
        UserPalettePort,
        UserRegistrationPort,
        Protocol,
    ):
        """Составной порт учётных записей, нужный auth- и identity-сценариям."""


@dataclass(frozen=True, slots=True)
class AuthServices:
    """Собранные auth- и identity-сценарии с общим throttle."""

    auth_service: SessionAuthService
    api_token_auth_service: ApiTokenAuthService
    create_api_token_use_case: CreateApiTokenUseCase
    list_api_tokens_query: ListApiTokensQuery
    revoke_api_token_use_case: RevokeApiTokenUseCase
    register_user_use_case: RegisterUserUseCase
    request_password_reset_use_case: RequestPasswordResetUseCase
    reset_password_use_case: ResetPasswordUseCase
    disable_user_use_case: DisableUserUseCase
    set_locale_use_case: SetLocaleUseCase
    set_palette_use_case: SetPaletteUseCase


def build_auth(
    *,
    users: _IdentityUserRepository,
    sessions: SessionStorePort,
    password_resets: PasswordResetStorePort,
    api_tokens: ApiTokenStorePort,
) -> AuthServices:
    """Собрать вход, регистрацию, восстановление пароля и CLI-токены."""
    # Один throttle на все auth-операции: ключи namespace'ов (`login:`,
    # `register:`, `reset:`) не пересекаются, а лимиты считаются раздельно.
    auth_throttle = InMemoryLoginThrottle()
    auth_service = SessionAuthService(
        users=users,
        sessions=sessions,
        throttle=auth_throttle,
    )
    register_user_use_case = RegisterUserUseCase(
        users=users,
        throttle=auth_throttle,
        enabled=registration_enabled(os.environ, detect_profile()),
    )
    request_password_reset_use_case = RequestPasswordResetUseCase(
        users=users,
        reset_tokens=password_resets,
        mailer=build_password_reset_mailer(detect_profile()),
        throttle=auth_throttle,
    )
    reset_password_use_case = ResetPasswordUseCase(
        reset_tokens=password_resets,
        throttle=auth_throttle,
    )
    disable_user_use_case = DisableUserUseCase(users=users)
    # CLI-токены: проверка Bearer идёт тем же throttle, что вход по паролю, но
    # ключи namespace'а `token:` в лимиты `login:`/`register:` не попадают.
    api_token_auth_service = ApiTokenAuthService(
        users=users,
        tokens=api_tokens,
        throttle=auth_throttle,
    )
    create_api_token_use_case = CreateApiTokenUseCase(tokens=api_tokens)
    list_api_tokens_query = ListApiTokensQuery(tokens=api_tokens)
    revoke_api_token_use_case = RevokeApiTokenUseCase(tokens=api_tokens)
    set_locale_use_case = SetLocaleUseCase(users=users)
    # Набор схем — из конфигурации UI: новая палитра подключается TOML-блоком,
    # а не правкой сценария и не миграцией CHECK-констрейнта.
    set_palette_use_case = SetPaletteUseCase(users=users, allowed=frozenset(UiConfig.load().palettes))
    return AuthServices(
        auth_service=auth_service,
        api_token_auth_service=api_token_auth_service,
        create_api_token_use_case=create_api_token_use_case,
        list_api_tokens_query=list_api_tokens_query,
        revoke_api_token_use_case=revoke_api_token_use_case,
        register_user_use_case=register_user_use_case,
        request_password_reset_use_case=request_password_reset_use_case,
        reset_password_use_case=reset_password_use_case,
        disable_user_use_case=disable_user_use_case,
        set_locale_use_case=set_locale_use_case,
        set_palette_use_case=set_palette_use_case,
    )


__all__ = ['AuthServices', 'build_auth']
