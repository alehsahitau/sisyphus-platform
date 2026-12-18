"""CLI-токены: выдача, список, отзыв и проверка предъявленного Bearer.

Токен — один principal с ролью пользователя, как cookie-сессия: отдельных
скоупов нет. Наружу отдаётся только `ApiTokenSummary`; сырой токен существует
ровно один раз — в результате выдачи, и в БД попадает лишь его SHA-256.

Порядок проверки предъявленного токена (`ApiTokenAuthService.resolve`) обязателен:
границы длины → throttle → хранилище → владелец. Длина проверяется до
хеширования, иначе мегабайтный `Authorization` превращался бы в CPU-нагрузчик.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

from src.application.errors import InvalidCommandError, NotFoundError
from src.application.identity.dto import ApiTokenRecord, ApiTokenSummary, IssuedApiToken
from src.application.shared.dto import AuthenticatedSessionDTO

if TYPE_CHECKING:
    from collections.abc import Callable

    from src.application.identity.ports import ApiTokenStorePort, LoginThrottlePort, UserCredentialPort

__all__ = [
    'MAX_ACTIVE_TOKENS_PER_USER',
    'MAX_API_TOKEN_LENGTH',
    'MAX_TOKEN_ID_LENGTH',
    'MAX_TOKEN_NAME_LENGTH',
    'MIN_API_TOKEN_LENGTH',
    'TOKEN_LAST_USED_WINDOW',
    'TOKEN_PREFIX_LENGTH',
    'TOKEN_THROTTLE_PREFIX',
    'ApiTokenAuthService',
    'CreateApiTokenUseCase',
    'ListApiTokensQuery',
    'RevokeApiTokenUseCase',
    'api_token_hash',
]

_log = logging.getLogger(__name__)

#: Namespace throttle: неверные токены не влияют на лимит входа по паролю.
TOKEN_THROTTLE_PREFIX = 'token:'  # noqa: S105 - префикс ключа throttle, не секрет

#: Токен — `token_urlsafe(32)` (~43 символа): короче не наше, длиннее — DoS на хеш.
MIN_API_TOKEN_LENGTH = 32
MAX_API_TOKEN_LENGTH = 512

#: Префикс строки списка: токен узнаваем, секрет не раскрыт.
TOKEN_PREFIX_LENGTH = 8

MAX_TOKEN_NAME_LENGTH = 60

#: Предел активных токенов пользователя: ограничивает рост списка и поверхность утечки.
MAX_ACTIVE_TOKENS_PER_USER = 20

#: `last_used_at` пишется не чаще окна: иначе поллинг CLI превращает чтение в запись.
TOKEN_LAST_USED_WINDOW = timedelta(seconds=5)

#: `token_id` — непрозрачный идентификатор, а не хеш: отзыв и список не раскрывают ключ поиска.
_TOKEN_ID_PREFIX = 'tok_'  # noqa: S105 - префикс идентификатора, не секрет

#: Граница длины `token_id` на входе отзыва: наш идентификатор короче 40 символов.
MAX_TOKEN_ID_LENGTH = 64


def api_token_hash(token: str) -> str:
    """SHA-256 предъявленного токена: единственная форма, в которой он хранится."""
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def _summary(record: ApiTokenRecord) -> ApiTokenSummary:
    """Отбросить хеш и владельца: наружу уходят только публичные поля."""
    return ApiTokenSummary(
        token_id=record.token_id,
        name=record.name,
        token_prefix=record.token_prefix,
        created_at=record.created_at,
        last_used_at=record.last_used_at,
        expires_at=record.expires_at,
        revoked_at=record.revoked_at,
    )


class ApiTokenAuthService:
    """Проверка Bearer-токена и сбор principal из владельца строки."""

    def __init__(
        self,
        *,
        users: UserCredentialPort,
        tokens: ApiTokenStorePort,
        throttle: LoginThrottlePort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Собрать сервис.

        Args:
            users: Порт учётных данных: владелец токена обязан существовать и быть активным.
            tokens: Хранилище токенов (поиск по хешу).
            throttle: Лимит неудачных проверок; обязателен, чтобы защиту нельзя
                было отключить незаметно для code review.
            clock: Источник времени (детерминированные тесты).
        """
        self._users = users
        self._tokens = tokens
        self._throttle = throttle
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def resolve(self, token: str) -> AuthenticatedSessionDTO | None:
        """Проверить предъявленный токен и вернуть актуального владельца.

        Отказ одинаков для неверного, отозванного, истёкшего и чужого токена:
        клиент не должен отличать «никогда не существовал» от «отозван».

        Args:
            token: Сырой токен из заголовка `Authorization`.

        Returns:
            Principal владельца либо `None`.

        Raises:
            TooManyAttemptsError: Проверка временно заблокирована по throttle.
        """
        if not token or not (MIN_API_TOKEN_LENGTH <= len(token) <= MAX_API_TOKEN_LENGTH):
            # Такой токен не может быть нашим: отказ без хеширования и без ключа
            # в счётчиках — тело запроса бывает произвольного размера.
            _log.debug('CLI-токен отклонён: длина вне диапазона', extra={'token_len': len(token)})
            return None
        digest = api_token_hash(token)
        throttle_key = f'{TOKEN_THROTTLE_PREFIX}{digest[:32]}'
        await self._throttle.check(throttle_key)
        record = await self._tokens.resolve(
            digest,
            now=self._clock(),
            touch_after=TOKEN_LAST_USED_WINDOW,
        )
        if record is None:
            await self._throttle.register_failure(throttle_key)
            _log.warning('CLI-токен отклонён: не активен', extra={'token_len': len(token)})
            return None
        user = await self._users.get_by_id(record.user_id)
        if user is None:
            await self._throttle.register_failure(throttle_key)
            _log.warning('CLI-токен отклонён: владелец не найден', extra={'user_id': record.user_id})
            return None
        if user.disabled_at is not None:
            # Строка отзывается вместе с сессиями в DisableUserUseCase; проверка
            # здесь закрывает окно кэша подтверждений и старые копии на других узлах.
            await self._throttle.register_failure(throttle_key)
            _log.warning('CLI-токен отклонён: аккаунт выключен', extra={'user_id': user.id})
            return None
        await self._throttle.register_success(throttle_key)
        return AuthenticatedSessionDTO(
            user_id=user.id,
            username=user.username,
            role=user.role,
            onboarding_status=user.onboarding_status,
            locale=user.locale,
            palette=user.palette,
        )


class CreateApiTokenUseCase:
    """Выдать новый CLI-токен владельцу."""

    def __init__(
        self,
        *,
        tokens: ApiTokenStorePort,
        clock: Callable[[], datetime] | None = None,
        token_factory: Callable[[], str] | None = None,
    ) -> None:
        """Собрать сценарий.

        Args:
            tokens: Хранилище токенов.
            clock: Источник времени.
            token_factory: Генератор сырого токена (подменяется в тестах).
        """
        self._tokens = tokens
        self._clock = clock or (lambda: datetime.now(tz=UTC))
        self._token_factory = token_factory or (lambda: secrets.token_urlsafe(32))

    async def execute(
        self,
        *,
        user_id: str,
        name: str,
        ttl: timedelta | None = None,
    ) -> IssuedApiToken:
        """Создать токен и вернуть его сырое значение ровно один раз.

        Args:
            user_id: Владелец из проверенной сессии, а не из тела запроса.
            name: Пользовательское имя для списка (1–60 символов после `strip`).
            ttl: Срок действия; `None` — бессрочный до отзыва.

        Returns:
            Выданный токен и публичные метаданные строки.

        Raises:
            InvalidCommandError: Пустое/длинное имя либо достигнут предел активных токенов.
        """
        normalized = name.strip()
        if not normalized:
            raise InvalidCommandError('Укажите название токена.')
        if len(normalized) > MAX_TOKEN_NAME_LENGTH:
            raise InvalidCommandError(f'Название токена не должно быть длиннее {MAX_TOKEN_NAME_LENGTH} символов.')
        now = self._clock()
        if await self._tokens.count_active(user_id=user_id, now=now) >= MAX_ACTIVE_TOKENS_PER_USER:
            raise InvalidCommandError('Достигнут предел активных токенов. Отзовите неиспользуемый.')
        token = self._token_factory()
        record = ApiTokenRecord(
            token_id=f'{_TOKEN_ID_PREFIX}{uuid4().hex}',
            user_id=user_id,
            name=normalized,
            token_hash=api_token_hash(token),
            token_prefix=token[:TOKEN_PREFIX_LENGTH],
            created_at=now,
            expires_at=now + ttl if ttl is not None else None,
        )
        created = await self._tokens.create(record)
        # Ни токена, ни префикса, ни имени: имя — пользовательский текст, а
        # остальное — секрет или его часть.
        _log.info(
            'CLI-токен создан',
            extra={'user_id': created.user_id, 'token_id': created.token_id},
        )
        return IssuedApiToken(token=token, summary=_summary(created))


class ListApiTokensQuery:
    """Список токенов владельца: активные первыми, внутри — новые первыми."""

    def __init__(self, *, tokens: ApiTokenStorePort) -> None:
        """Привязать запрос к хранилищу."""
        self._tokens = tokens

    async def execute(self, *, user_id: str) -> tuple[ApiTokenSummary, ...]:
        """Вернуть публичные строки владельца без хеша и сырого значения."""
        records = await self._tokens.list_for_user(user_id)
        ordered = sorted(records, key=lambda item: (item.revoked_at is not None, -item.created_at.timestamp()))
        return tuple(_summary(record) for record in ordered)


class RevokeApiTokenUseCase:
    """Отозвать токен владельца (идемпотентно)."""

    def __init__(
        self,
        *,
        tokens: ApiTokenStorePort,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        """Привязать сценарий к хранилищу и часам."""
        self._tokens = tokens
        self._clock = clock or (lambda: datetime.now(tz=UTC))

    async def execute(self, *, user_id: str, token_id: str) -> None:
        """Пометить строку отозванной.

        Raises:
            InvalidCommandError: Пустой или заведомо не наш идентификатор.
            NotFoundError: Строки нет либо она принадлежит другому пользователю;
                ответ намеренно не различает эти случаи.
        """
        normalized = token_id.strip()
        if not normalized or len(normalized) > MAX_TOKEN_ID_LENGTH:
            raise InvalidCommandError('Некорректный идентификатор токена.')
        revoked = await self._tokens.revoke(user_id=user_id, token_id=normalized, now=self._clock())
        if not revoked:
            _log.warning(
                'CLI-токен не отозван: не найден или чужой', extra={'user_id': user_id, 'token_id': normalized}
            )
            raise NotFoundError('Токен не найден.')
        _log.info('CLI-токен отозван', extra={'user_id': user_id, 'token_id': normalized})
