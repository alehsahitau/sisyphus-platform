"""Чистое бизнес-ядро платформы (`src/domain`).

Инвариант Clean Architecture: в пакете `src/domain` категорически запрещены
импорты `langchain`, `langgraph`, `deepagents`, `sqlalchemy`, `asyncpg`,
`psycopg`, `httpx`, `phoenix`.
"""

from src.domain.entities import (
    DEFAULT_LOCALE,
    USER_LOCALES,
    USER_ROLES,
    User,
)
from src.domain.exceptions import (
    AuthenticationFailedError,
    DomainError,
    InvalidOnboardingTransitionError,
)
from src.domain.ports import (
    ObjectStorePort,
    UserRepositoryPort,
)
from src.domain.value_objects import (
    DiffApprovalStatus,
    OnboardingStatus,
)

__all__ = [
    'AuthenticationFailedError',
    'DiffApprovalStatus',
    'DomainError',
    'InvalidOnboardingTransitionError',
    'ObjectStorePort',
    'OnboardingStatus',
    'User',
    'UserRepositoryPort',
]
