"""Прикладные порты идентичности, доступа и удаления данных пользователя."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

from src.domain.ports import UserRepositoryPort

if TYPE_CHECKING:
    from datetime import datetime, timedelta

    from src.application.identity.dto import (
        ApiTokenRecord,
        AuthSessionDTO,
        CreateUserResult,
        PasswordResetRecord,
        SessionRecord,
    )
    from src.application.shared.dto import AuthenticatedSessionDTO
    from src.domain.entities import User

__all__ = [
    'AccountDataPort',
    'AgentRegistryPort',
    'AgentSpecView',
    'ApiTokenStorePort',
    'AuthPort',
    'DeclarativeMemoryStorePort',
    'DeletionLedgerPort',
    'DeletionTombstonePort',
    'IdentityUserRepositoryPort',
    'LoginThrottlePort',
    'MailerPort',
    'PasswordResetStorePort',
    'SessionAuthPort',
    'SessionStorePort',
    'UserCredentialPort',
    'UserLocalePort',
    'UserLookupPort',
    'UserPalettePort',
    'UserRegistrationPort',
    'UserStoreCleanupPort',
]


@runtime_checkable
class AgentSpecView(Protocol):
    """Узкое представление `AgentSpec` для прикладного слоя (без импорта agent_core)."""

    @property
    def name(self) -> str:
        """Идентификатор агента."""
        ...

    @property
    def provider(self) -> str | None:
        """Профиль провайдера из спеки либо `None`."""
        ...


@runtime_checkable
class AgentRegistryPort(Protocol):
    """Узкий порт реестра агентов для проверки ролевого доступа и выбора спеки."""

    @property
    def default_agent(self) -> str | None:
        """Вернуть идентификатор агента по умолчанию."""
        ...

    def names(self) -> tuple[str, ...]:
        """Вернуть кортеж всех зарегистрированных идентификаторов агентов."""
        ...

    def check_access(self, name: str | None, *, user_role: str | None = None) -> AgentSpecView:
        """Проверить существование агента и доступ для роли пользователя (`user_role`)."""
        ...


@runtime_checkable
class AuthPort(Protocol):
    """Порт аутентификации учётных записей (хеширование паролей и выдача `user.id`)."""

    async def authenticate(self, username: str, password: str) -> AuthenticatedSessionDTO | None:
        """Проверить логин и пароль; вернуть `AuthenticatedSessionDTO` либо `None`."""
        ...


@runtime_checkable
class UserCredentialPort(Protocol):
    """Минимальный порт учётных данных для сессионной аутентификации."""

    async def get_by_id(self, user_id: str) -> User | None:
        """Найти пользователя по стабильному `user_id`."""
        ...

    async def get_by_username(self, username: str) -> User | None:
        """Найти пользователя по нормализованному логину."""
        ...

    async def verify_password(self, user_id: str, password: str) -> bool:
        """Проверить пароль без раскрытия хеша наружу."""
        ...

    async def burn_password_check(self, password: str) -> None:
        """Выполнить проверку против dummy-хеша (выравнивание времени отклика).

        Нужна, когда пользователь не найден: без неё ответ на неизвестный логин
        быстрее ответа на верный, что раскрывает существование учётной записи.
        """
        ...


@runtime_checkable
class LoginThrottlePort(Protocol):
    """Лимит попыток операции по ключу (окно неудач и блокировка).

    Ключ включает namespace вызывающего сценария (`login:`, `register:`,
    `reset:`), поэтому счётчики разных операций не сбрасывают и не блокируют
    друг друга.
    """

    async def check(self, username: str) -> None:
        """Отказать, если ключ временно заблокирован."""
        ...

    async def register_failure(self, username: str) -> None:
        """Учесть неудачную попытку."""
        ...

    async def register_success(self, username: str) -> None:
        """Сбросить счётчик после успешной операции."""
        ...


@runtime_checkable
class UserLookupPort(Protocol):
    """Поиск учётной записи для восстановления доступа по логину или email."""

    async def get_by_identifier(self, identifier: str) -> User | None:
        """Найти пользователя по нормализованному логину либо email."""
        ...

    async def get_by_email(self, email: str) -> User | None:
        """Найти пользователя по email (регистронезависимо)."""
        ...


@runtime_checkable
class UserRegistrationPort(Protocol):
    """Создание и выключение учётных записей.

    `disable_user` пишет `disabled_at` и отзывает все сессии и CLI-токены
    пользователя в одной транзакции: иначе между записью флага и отзывом
    остаётся окно, в котором выключенный аккаунт продолжает работать по старой
    cookie или Bearer.
    """

    async def create_user(
        self,
        *,
        user_id: str,
        username: str,
        password: str,
        email: str | None,
    ) -> CreateUserResult:
        """Создать пользователя; вернуть конфликт логина/email вместо исключения."""
        ...

    async def disable_user(self, *, user_id: str, now: datetime) -> None:
        """Выключить аккаунт и отозвать его сессии и CLI-токены (идемпотентно)."""
        ...


@runtime_checkable
class UserLocalePort(Protocol):
    """Смена языка интерфейса учётной записи.

    Запись адресуется `user_id`, а не логину: владельца определяет проверенная
    сессия, и чужой `user_id` не должен приходить из клиентского ввода.
    """

    async def set_locale(self, *, user_id: str, locale: str) -> User:
        """Записать язык интерфейса и вернуть обновлённого пользователя.

        Raises:
            ValueError: Пользователь не найден.
        """
        ...


@runtime_checkable
class UserPalettePort(Protocol):
    """Смена схемы оформления учётной записи.

    Адресация — по `user_id` из проверенной сессии: имя палитры приходит из
    клиента, но владельца определяет сервер, иначе чужой профиль менялся бы
    подстановкой идентификатора.
    """

    async def set_palette(self, *, user_id: str, palette: str) -> User:
        """Записать схему оформления и вернуть обновлённого пользователя.

        Raises:
            ValueError: Пользователь не найден.
        """
        ...


@runtime_checkable
class IdentityUserRepositoryPort(
    UserRepositoryPort,
    UserCredentialPort,
    UserLookupPort,
    UserLocalePort,
    UserPalettePort,
    UserRegistrationPort,
    Protocol,
):
    """Составной порт учётной записи для auth-, identity- и provisioning-контуров.

    Хранилище пользователей одно, но сценарии видят разные срезы; composition
    root связывает единый адаптер со всеми возможностями сразу. Наследование
    сохраняет доменный `UserRepositoryPort` (чтение, сохранение и онбординг) и
    добавляет прикладные операции входа, восстановления доступа, удаления и
    настроек профиля.
    """


@runtime_checkable
class PasswordResetStorePort(Protocol):
    """Хранилище одноразовых reset-токенов."""

    async def issue(self, record: PasswordResetRecord) -> None:
        """Выдать токен, погасив прежние неиспользованные токены пользователя."""
        ...

    async def consume_and_reset(self, *, token_hash: str, password: str, now: datetime) -> str | None:
        """Атомарно погасить токен, сменить пароль и отозвать сессии и CLI-токены.

        Восстановление пароля — действие после возможной компрометации: доступ
        по cookie и по Bearer не должен её пережить.

        Returns:
            `user_id` при успехе; `None`, если токен неизвестен, истёк или уже
            использован. Повторный вызов с тем же токеном не меняет пароль.
        """
        ...


@runtime_checkable
class MailerPort(Protocol):
    """Доставка ссылки восстановления.

    `available=False` означает, что SMTP-инфраструктуры нет: сценарий обязан
    отказать до обращения к БД и не выдавать себя за отправку письма.
    """

    @property
    def available(self) -> bool:
        """Можно ли доставить письмо."""
        ...

    @property
    def inline_delivery(self) -> bool:
        """Возвращать ли ссылку в ответе (только стенд без почты)."""
        ...

    async def send_password_reset(self, *, email: str, reset_url: str, locale: str = 'ru') -> None:
        """Отправить ссылку восстановления; URL не логируется."""
        ...


@runtime_checkable
class SessionStorePort(Protocol):
    """Хранилище opaque-сессий."""

    async def create(self, session: SessionRecord) -> SessionRecord:
        """Сохранить сессию (идемпотентно по `session_id`)."""
        ...

    async def get(self, session_id: str) -> SessionRecord | None:
        """Вернуть сессию по хешу токена."""
        ...

    async def revoke(self, session_id: str, *, now: datetime) -> None:
        """Отозвать сессию (идемпотентно)."""
        ...


@runtime_checkable
class SessionAuthPort(AuthPort, Protocol):
    """Аутентификация + серверные сессии для UI."""

    async def login(self, username: str, password: str) -> AuthSessionDTO | None:
        """Проверить пароль и создать opaque-сессию."""
        ...

    async def issue_session(self, user: User) -> AuthSessionDTO:
        """Выдать opaque-сессию уже созданному пользователю (регистрация)."""
        ...

    async def resolve(self, token: str) -> AuthenticatedSessionDTO | None:
        """Проверить токен и вернуть актуального пользователя."""
        ...

    async def logout(self, token: str) -> None:
        """Отозвать сессию по токену."""
        ...


@runtime_checkable
class ApiTokenStorePort(Protocol):
    """Хранилище CLI-токенов: SHA-256 at rest и `last_used_at` не чаще окна.

    Сырой токен в хранилище не попадает: поиск идёт по хешу, а отзыв и показ в
    списке адресуются стабильным `token_id`. Истёкший и отозванный токен
    `resolve` не возвращает — это единственный источник истины о сроке.
    """

    async def create(self, record: ApiTokenRecord) -> ApiTokenRecord:
        """Сохранить строку токена и вернуть её как записано."""
        ...

    async def resolve(
        self,
        token_hash: str,
        *,
        now: datetime,
        touch_after: timedelta,
    ) -> ApiTokenRecord | None:
        """Вернуть активный токен; отметка использования — не чаще `touch_after`."""
        ...

    async def list_for_user(self, user_id: str) -> tuple[ApiTokenRecord, ...]:
        """Вернуть все строки владельца, новые первыми."""
        ...

    async def count_active(self, *, user_id: str, now: datetime) -> int:
        """Посчитать активные токены владельца (не отозванные и не истёкшие)."""
        ...

    async def revoke(self, *, user_id: str, token_id: str, now: datetime) -> bool:
        """Отозвать токен владельца; `False` — строки нет либо она чужая."""
        ...


@runtime_checkable
class DeclarativeMemoryStorePort(Protocol):
    """Очистка legacy-копии пользовательских данных в Store.

    Новые данные в Store не зеркалируются: авторитетные данные живут в
    прикладных таблицах, поэтому порт умеет лишь удалить строки, оставшиеся от
    прежних версий.
    """

    async def delete_user_legacy_memory(self, *, user_id: str) -> None:
        """Удалить legacy Markdown-копию пользовательских данных из `Store`."""
        ...


@runtime_checkable
class AccountDataPort(Protocol):
    """Полное удаление данных аккаунта (идемпотентно)."""

    @property
    def durable(self) -> bool:
        """Вернуть `True`, если удаление подтверждается durable-хранилищем.

        Без durable-хранилища данные переживают удаление в памяти процесса,
        поэтому сценарии удаления обязаны отказать до мутаций.
        """
        ...

    async def delete_user_data(self, *, user_id: str) -> None:
        """Удалить все прикладные данные пользователя, включая PII.

        Реализация обязана записать durable tombstone в той же транзакции, что
        и удаление: после commit новые запуски и строки пользователя запрещены.
        """
        ...

    async def is_user_deleted(self, *, user_id: str) -> bool:
        """Вернуть `True`, если аккаунт удалён и новые строки запрещены."""
        ...


@runtime_checkable
class DeletionLedgerPort(Protocol):
    """Внешний append-only реестр удалённых аккаунтов.

    Реестр хранится вне восстанавливаемого окна PostgreSQL: бэкап или PITR
    возвращает `app.*` и `langgraph.*` на момент копии, но не реестр. После
    restore replay читает реестр и повторяет удаление, поэтому реестр обязан
    быть durable до удаления данных и не зависеть от восстанавливаемой БД.
    """

    async def append(self, *, user_id: str, deleted_at: datetime) -> None:
        """Durable-записать факт удаления пользователя до мутации данных.

        Инвариант: запись должна пережить сбой процесса сразу после возврата
        (`fsync`), иначе удаление нельзя считать распространённым на бэкапы.
        Повторная запись того же пользователя допустима: replay идемпотентен.

        Raises:
            DeletionLedgerError: Если запись не подтверждена хранилищем.
        """
        ...


@runtime_checkable
class DeletionTombstonePort(Protocol):
    """Durable-признак удалённого аккаунта для fencing исполнения и приёма."""

    async def is_user_deleted(self, *, user_id: str) -> bool:
        """Вернуть `True`, если для пользователя зафиксирована точка отзыва."""
        ...


@runtime_checkable
class UserStoreCleanupPort(Protocol):
    """Очистка Store-строк пользователя во всех схемах LangGraph."""

    async def delete_user_store(self, *, user_id: str) -> int:
        """Удалить строки с префиксом `<user_id>.` во всех схемах; вернуть число удалённых."""
        ...
