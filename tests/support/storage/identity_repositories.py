"""In-memory адаптеры identity: пользователи, локальная аутентификация, сессии и CLI-токены."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from src.application.identity.auth import forget_session_hash, forget_user_confirmations
from src.application.identity.dto import ApiTokenRecord, CreateUserResult, PasswordResetRecord
from src.application.identity.registration import MAX_PASSWORD_LENGTH
from src.application.shared.dto import AuthenticatedSessionDTO
from src.domain.entities import User
from src.domain.value_objects import OnboardingStatus
from src.infrastructure.security.passwords import dummy_password_hash, hash_password, verify_password

if TYPE_CHECKING:
    from datetime import datetime, timedelta

    from src.application.identity.dto import SessionRecord


class InMemoryUserRepository:
    """Реализация `UserRepositoryPort` и хранения хешей паролей для локального контура и тестов."""

    def __init__(self) -> None:
        """Инициализировать пустой репозиторий без учётных записей по умолчанию.

        Создание пользователей — явное: либо `register_user` в composition root,
        либо provisioning-команда оператора.
        """
        self._users_by_id: dict[str, User] = {}
        self._id_by_username: dict[str, str] = {}
        self._password_hashes: dict[str, str] = {}
        self._reset_tokens: InMemoryPasswordResetRepository | None = None
        self._sessions: InMemorySessionRepository | None = None
        self._api_tokens: InMemoryApiTokenRepository | None = None

    def bind_reset_tokens(self, tokens: InMemoryPasswordResetRepository) -> None:
        """Связать с хранилищем reset-токенов для гашения ссылок при disable."""
        self._reset_tokens = tokens

    def bind_auth_stores(
        self,
        *,
        sessions: InMemorySessionRepository,
        api_tokens: InMemoryApiTokenRepository,
    ) -> None:
        """Связать credential-хранилища: disable обязан отзывать их как PostgreSQL.

        Без связывания (отдельный двойник в узком юнит-тесте) отзыв пропускается —
        это единственная допустимая разница, а не другая семантика.
        """
        self._sessions = sessions
        self._api_tokens = api_tokens

    def register_user(
        self,
        *,
        user_id: str,
        username: str,
        password: str,
        role: str = 'user',
        onboarding_status: OnboardingStatus = OnboardingStatus.REGISTERED,
    ) -> User:
        """Зарегистрировать пользователя с криптографическим хешем пароля."""
        normalized_username = username.strip().lower()
        user = User(
            id=user_id,
            username=normalized_username,
            role=role,
            onboarding_status=onboarding_status,
        )
        self._users_by_id[user.id] = user
        self._id_by_username[normalized_username] = user.id
        self._password_hashes[user.id] = hash_password(password)
        return user

    def get_password_hash(self, user_id: str) -> str | None:
        """Вернуть сохранённый хеш пароля пользователя."""
        return self._password_hashes.get(user_id)

    async def verify_password(self, user_id: str, password: str) -> bool:
        """Проверить пароль пользователя без раскрытия хеша."""
        if len(password) > MAX_PASSWORD_LENGTH:
            return False
        pwd_hash = self._password_hashes.get(user_id)
        return pwd_hash is not None and verify_password(password, pwd_hash)

    async def burn_password_check(self, password: str) -> None:
        """Выполнить scrypt против dummy-хеша (выравнивание времени отклика)."""
        if len(password) > MAX_PASSWORD_LENGTH:
            return
        verify_password(password, dummy_password_hash())

    async def get_by_id(self, user_id: str) -> User | None:
        """Найти пользователя по стабильному внутреннему `user.id`."""
        return self._users_by_id.get(user_id)

    async def get_by_username(self, username: str) -> User | None:
        """Найти пользователя по логину / email."""
        uid = self._id_by_username.get(username.strip().lower())
        return self._users_by_id.get(uid) if uid else None

    async def get_by_identifier(self, identifier: str) -> User | None:
        """Найти пользователя по логину либо email."""
        normalized = identifier.strip().lower()
        user = await self.get_by_username(normalized)
        if user is not None:
            return user
        return await self.get_by_email(normalized)

    async def get_by_email(self, email: str) -> User | None:
        """Найти пользователя по email без учёта регистра."""
        normalized = email.strip().lower()
        if not normalized:
            return None
        for user in self._users_by_id.values():
            if user.email == normalized:
                return user
        return None

    async def save(self, user: User) -> User:
        """Сохранить или обновить пользователя."""
        self._users_by_id[user.id] = user
        self._id_by_username[user.username.strip().lower()] = user.id
        return user

    async def update_onboarding_status(self, user_id: str, status: OnboardingStatus) -> User:
        """Обновить статус онбординга пользователя с проверкой графа переходов."""
        current = self._users_by_id.get(user_id)
        if current is None:
            raise ValueError(f'Пользователь {user_id!r} не найден')
        if current.onboarding_status == status:
            return current
        updated = current.with_onboarding_status(status)
        self._users_by_id[user_id] = updated
        return updated

    async def create_user(
        self,
        *,
        user_id: str,
        username: str,
        password: str,
        email: str | None,
    ) -> CreateUserResult:
        """Создать пользователя; вернуть конфликт логина/email как в PostgreSQL-адаптере."""
        normalized = username.strip().lower()
        if normalized in self._id_by_username:
            return CreateUserResult(user=None, conflict='username')
        normalized_email = email.strip().lower() if email else None
        if normalized_email and any(user.email == normalized_email for user in self._users_by_id.values()):
            return CreateUserResult(user=None, conflict='email')
        self._users_by_id[user_id] = User(
            id=user_id,
            username=normalized,
            email=normalized_email,
        )
        self._id_by_username[normalized] = user_id
        self._password_hashes[user_id] = hash_password(password)
        return CreateUserResult(user=self._users_by_id[user_id])

    async def disable_user(self, *, user_id: str, now: datetime) -> None:
        """Выключить аккаунт и отозвать сессии, CLI-токены и reset-ссылки.

        Тот же набор, что у PostgreSQL-адаптера: выключенный аккаунт не должен
        продолжать работать по старой cookie или Bearer после commit.
        """
        current = self._users_by_id.get(user_id)
        if current is None:
            raise ValueError(f'Пользователь {user_id!r} не найден')
        if current.disabled_at is None:
            self._users_by_id[user_id] = replace(current, disabled_at=now)
        if self._sessions is not None:
            await self._sessions.revoke_all_for_user(user_id, now=now)
        if self._api_tokens is not None:
            await self._api_tokens.revoke_all_for_user(user_id, now=now)
        if self._reset_tokens is not None:
            self._reset_tokens.invalidate_for_user(user_id)

    async def set_locale(self, *, user_id: str, locale: str) -> User:
        """Записать язык интерфейса; неизвестный `user_id` — ошибка, как в PostgreSQL."""
        current = self._users_by_id.get(user_id)
        if current is None:
            raise ValueError(f'Пользователь {user_id!r} не найден')
        updated = current.with_locale(locale)
        self._users_by_id[user_id] = updated
        return updated

    async def set_palette(self, *, user_id: str, palette: str) -> User:
        """Записать схему оформления; неизвестный `user_id` — ошибка, как в PostgreSQL."""
        current = self._users_by_id.get(user_id)
        if current is None:
            raise ValueError(f'Пользователь {user_id!r} не найден')
        updated = replace(current, palette=palette)
        self._users_by_id[user_id] = updated
        return updated

    def set_password(self, user_id: str, password: str) -> None:
        """Сменить хеш пароля (используется reset-хранилищем тестового двойника)."""
        self._password_hashes[user_id] = hash_password(password)


class LocalPasswordAuthService:
    """Реализация прикладного порта `AuthPort` поверх `InMemoryUserRepository`."""

    def __init__(self, user_repo: InMemoryUserRepository) -> None:
        """Инициализировать сервис аутентификации."""
        self._user_repo = user_repo

    async def authenticate(self, username: str, password: str) -> AuthenticatedSessionDTO | None:
        """Проверить учётные данные и вернуть `AuthenticatedSessionDTO` со стабильным `user.id`."""
        user = await self._user_repo.get_by_username(username)
        if user is None:
            return None
        pwd_hash = self._user_repo.get_password_hash(user.id)
        if not pwd_hash or not verify_password(password, pwd_hash):
            return None
        return AuthenticatedSessionDTO(
            user_id=user.id,
            username=user.username,
            role=user.role,
            onboarding_status=user.onboarding_status,
            locale=user.locale,
            palette=user.palette,
        )


class InMemorySessionRepository:
    """In-memory хранилище opaque-сессий для локального контура и тестов."""

    def __init__(self) -> None:
        """Инициализировать пустой набор сессий."""
        self._sessions: dict[str, SessionRecord] = {}

    async def create(self, session: SessionRecord) -> SessionRecord:
        """Сохранить сессию (идемпотентно по `session_id`)."""
        self._sessions[session.session_id] = session
        return session

    async def get(self, session_id: str) -> SessionRecord | None:
        """Вернуть сессию по хешу токена."""
        return self._sessions.get(session_id)

    async def revoke(self, session_id: str, *, now: datetime) -> None:
        """Отозвать сессию, сохранив время отзыва."""
        session = self._sessions.get(session_id)
        if session is not None and session.revoked_at is None:
            from dataclasses import replace  # noqa: PLC0415 - минимальный локальный импорт

            self._sessions[session_id] = replace(session, revoked_at=now)
        forget_session_hash(session_id)

    async def revoke_all_for_user(self, user_id: str, *, now: datetime) -> int:
        """Отозвать все активные сессии пользователя; вернуть число отозванных."""
        from dataclasses import replace  # noqa: PLC0415 - минимальный локальный импорт

        revoked = 0
        for session_id, session in list(self._sessions.items()):
            if session.user_id == user_id and session.revoked_at is None:
                self._sessions[session_id] = replace(session, revoked_at=now)
                revoked += 1
        forget_user_confirmations(user_id)
        return revoked


class InMemoryApiTokenRepository:
    """CLI-токены для тестового контура: те же правила, что у PostgreSQL-адаптера.

    Двойник повторяет семантику порта, а не CRUD: активность (`revoked_at`,
    `expires_at`), окно `last_used_at` и владелец при отзыве. Расхождение с
    адаптером ловит parity-контур, а не отдельные ожидания в тестах.
    """

    def __init__(self) -> None:
        """Инициализировать пустой набор токенов."""
        self._records: dict[str, ApiTokenRecord] = {}

    async def create(self, record: ApiTokenRecord) -> ApiTokenRecord:
        """Сохранить строку токена."""
        self._records[record.token_id] = record
        return record

    async def resolve(
        self,
        token_hash: str,
        *,
        now: datetime,
        touch_after: timedelta,
    ) -> ApiTokenRecord | None:
        """Вернуть активный токен; отметка использования — не чаще окна."""
        for token_id, record in list(self._records.items()):
            if record.token_hash != token_hash:
                continue
            if record.revoked_at is not None:
                return None
            if record.expires_at is not None and record.expires_at <= now:
                return None
            if record.last_used_at is None or record.last_used_at < now - touch_after:
                updated = replace(record, last_used_at=now)
                self._records[token_id] = updated
                return updated
            return record
        return None

    async def list_for_user(self, user_id: str) -> tuple[ApiTokenRecord, ...]:
        """Вернуть все строки владельца, новые первыми."""
        return tuple(
            sorted(
                (record for record in self._records.values() if record.user_id == user_id),
                key=lambda item: item.created_at,
                reverse=True,
            )
        )

    async def count_active(self, *, user_id: str, now: datetime) -> int:
        """Посчитать активные токены владельца."""
        return sum(
            1
            for record in self._records.values()
            if record.user_id == user_id
            and record.revoked_at is None
            and (record.expires_at is None or record.expires_at > now)
        )

    async def revoke(self, *, user_id: str, token_id: str, now: datetime) -> bool:
        """Отозвать токен владельца; повтор сохраняет первое время отзыва."""
        record = self._records.get(token_id)
        if record is None or record.user_id != user_id:
            return False
        if record.revoked_at is None:
            self._records[token_id] = replace(record, revoked_at=now)
        return True

    async def revoke_all_for_user(self, user_id: str, *, now: datetime) -> int:
        """Отозвать все активные токены владельца; вернуть число отозванных.

        Не входит в прикладной порт: это каскад disable/reset, который в
        PostgreSQL выполняет `UPDATE ... WHERE user_id`, а не отдельный сценарий.
        """
        revoked = 0
        for token_id, record in list(self._records.items()):
            if record.user_id == user_id and record.revoked_at is None:
                self._records[token_id] = replace(record, revoked_at=now)
                revoked += 1
        return revoked


class InMemoryPasswordResetRepository:
    """Одноразовые reset-токены для тестового контура."""

    def __init__(
        self,
        *,
        users: InMemoryUserRepository,
        sessions: InMemorySessionRepository,
        api_tokens: InMemoryApiTokenRepository | None = None,
    ) -> None:
        """Связать с пользователями и credential-хранилищами: consume отзывает доступ.

        `api_tokens` необязателен для узких юнит-тестов, но композиция
        (`build_inmemory_storage`) передаёт его, чтобы смена пароля отзывала PAT
        так же, как PostgreSQL-адаптер.
        """
        self._users = users
        self._sessions = sessions
        self._api_tokens = api_tokens
        self._records: dict[str, PasswordResetRecord] = {}
        self._used: set[str] = set()
        users.bind_reset_tokens(self)

    def invalidate_for_user(self, user_id: str) -> int:
        """Погасить все неиспользованные токены пользователя; вернуть их число."""
        invalidated = 0
        for token_hash, record in self._records.items():
            if record.user_id == user_id and token_hash not in self._used:
                self._used.add(token_hash)
                invalidated += 1
        return invalidated

    @property
    def issued_hashes(self) -> tuple[str, ...]:
        """Вернуть выданные хеши токенов (в тестовом двойнике токен не хранится)."""
        return tuple(self._records)

    async def issue(self, record: PasswordResetRecord) -> None:
        """Выдать токен, погасив прежние неиспользованные токены пользователя."""
        for token_hash, existing in list(self._records.items()):
            if existing.user_id == record.user_id and token_hash not in self._used:
                self._used.add(token_hash)
        self._records[record.token_hash] = record

    async def consume_and_reset(self, *, token_hash: str, password: str, now: datetime) -> str | None:
        """Погасить токен, сменить пароль и отозвать сессии и CLI-токены.

        Смена пароля — действие после возможной компрометации: PAT не должен её
        пережить, поэтому двойник повторяет блок отзыва PostgreSQL-адаптера.
        """
        record = self._records.get(token_hash)
        if record is None or token_hash in self._used or record.expires_at <= now:
            return None
        self._used.add(token_hash)
        self._users.set_password(record.user_id, password)
        await self._sessions.revoke_all_for_user(record.user_id, now=now)
        if self._api_tokens is not None:
            await self._api_tokens.revoke_all_for_user(record.user_id, now=now)
        return record.user_id


__all__ = [
    'InMemoryApiTokenRepository',
    'InMemoryPasswordResetRepository',
    'InMemorySessionRepository',
    'InMemoryUserRepository',
]
