"""Настройки персистентности LangGraph (`AsyncPostgresSaver`, `AsyncPostgresStore`)."""

from __future__ import annotations

import os
from typing import ClassVar
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

from pydantic import Field, SecretStr, field_validator

from src.infrastructure.config import BaseAppConfig, ConfigSection
from src.infrastructure.logging import get_logger

_log = get_logger(__name__)


class PostgresPoolSection(ConfigSection):
    """Параметры пула соединений `psycopg_pool.AsyncConnectionPool`.

    Attributes:
        min_size: Минимальное число открытых соединений в пуле.
        max_size: Максимальное число соединений в пуле.
        timeout: Таймаут ожидания свободного соединения из пула (секунды).
        max_idle: Время простоя соединения до закрытия (секунды).
        max_lifetime: Максимальное время жизни соединения (секунды).
        prepared_statements: Готовить ли server-side statements. `False`
            отключает `prepare_threshold` — нужно для PgBouncer без поддержки
            prepared statements.
    """

    min_size: int = Field(default=1, ge=0)
    max_size: int = Field(default=10, ge=1)
    timeout: float = Field(default=10.0, gt=0)
    max_idle: float = Field(default=300.0, gt=0)
    max_lifetime: float = Field(default=3600.0, gt=0)
    prepared_statements: bool = True


class PersistenceConfig(BaseAppConfig):
    """Конфигурация слоя персистентности LangGraph.

    Читает `config/persistence.toml` и переменные `PERSISTENCE_*` (а также
    подхватывает `DATABASE_URL`, если `PERSISTENCE_DSN` не задан явно),
    автоматически нормализуя схему драйвера `postgresql+asyncpg://` в
    совместимый с `psycopg` формат `postgresql://` и выставляя `search_path`.

    Attributes:
        dsn: Строка подключения к PostgreSQL.
        schema_name: Имя схемы PostgreSQL для таблиц LangGraph.
        auto_setup: Запускать ли `.setup()` при инициализации. В production
            выключается оверлеем `config/persistence.prod.toml`: схему меняет
            release-job, а не UI/worker.
        allow_in_memory_fallback: Разрешён ли переход на `InMemorySaver` при
            недоступной БД. По умолчанию `false`: «успешный» ответ в памяти
            теряется при рестарте, поэтому включать только тестовым процессам.
        pool: Настройки пула соединений `psycopg_pool`; `prepared_statements=false`
            нужно для PgBouncer без поддержки server-side prepared statements.
    """

    config_files: ClassVar[tuple[str, ...]] = ('config/persistence.toml',)
    model_config = BaseAppConfig.build_config(env_prefix='PERSISTENCE_')

    dsn: SecretStr | None = Field(default=None)
    schema_name: str = Field(default='langgraph', min_length=1)
    auto_setup: bool = True
    allow_in_memory_fallback: bool = False
    pool: PostgresPoolSection = Field(default_factory=PostgresPoolSection)

    @field_validator('schema_name')
    @classmethod
    def _validate_schema_name(cls, value: str) -> str:
        """Проверить, что имя схемы является безопасным SQL-идентификатором.

        Args:
            value: Имя схемы БД.

        Returns:
            Очищенное имя схемы.

        Raises:
            ValueError: Если имя содержит недопустимые символы.
        """
        cleaned = value.strip()
        if not cleaned.replace('_', '').isalnum() or cleaned[0].isdigit():
            raise ValueError(f'Некорректное имя схемы PostgreSQL: {value!r}')
        return cleaned

    def resolved_raw_dsn(self) -> str:
        """Вернуть исходный DSN из `PERSISTENCE_DSN` или `DATABASE_URL`.

        Returns:
            Строка подключения к PostgreSQL.

        Raises:
            ValueError: Если не задан ни `PERSISTENCE_DSN`, ни `DATABASE_URL`.
        """
        if self.dsn is not None and self.dsn.get_secret_value().strip():
            return self.dsn.get_secret_value().strip()
        env_url = os.getenv('DATABASE_URL', '').strip()
        if env_url:
            return env_url
        raise ValueError(
            'Не задан DSN для PostgreSQL: укажите PERSISTENCE_DSN или DATABASE_URL '
            'либо выполните `make env` — он создаст environment/.env.local из шаблона'
        )

    def psycopg_conninfo(self) -> str:
        """Собрать conninfo для `psycopg` с нормализацией драйвера и `search_path`.

        Преобразует `postgresql+asyncpg://` или `postgres+psycopg://` в стандартный
        URI `postgresql://` и добавляет `-c search_path=<schema_name>,public`, чтобы
        `AsyncPostgresSaver` и `AsyncPostgresStore` работали в изолированной схеме.

        Returns:
            Валидный URI для `psycopg` / `AsyncConnectionPool`.
        """
        raw = self.resolved_raw_dsn()
        parsed = urlparse(raw)
        scheme = parsed.scheme.split('+', maxsplit=1)[0]
        if scheme == 'postgres':
            scheme = 'postgresql'

        query_params = dict(parse_qsl(parsed.query, keep_blank_values=True))
        search_opt = f'-c search_path={self.schema_name},public'
        existing_opts = query_params.get('options', '').strip()
        if 'search_path' in existing_opts:
            # DSN сильнее конфига: молча подменять чужой search_path нельзя,
            # иначе схема LangGraph окажется не там, где ожидает конфигурация.
            _log.warning(
                'search_path из DSN имеет приоритет над schema_name',
                extra={'schema': self.schema_name},
            )
        else:
            query_params['options'] = f'{existing_opts} {search_opt}'.strip()

        # `quote_via=quote`: libpq не декодирует `+` как пробел, поэтому стандартный
        # `urlencode` ломает `options` (`-c+search_path` → параметр `+search_path`).
        return urlunparse(parsed._replace(scheme=scheme, query=urlencode(query_params, quote_via=quote)))

    def check_invariants(self) -> None:
        """Проверить согласованность параметров пула и production-политику.

        Raises:
            ValueError: Если `min_size > max_size` или в production включён
                memory-fallback/runtime-DDL.
        """
        if self.pool.min_size > self.pool.max_size:
            raise ValueError(
                f'pool.min_size={self.pool.min_size} не может превышать pool.max_size={self.pool.max_size}'
            )
        if self.is_production and self.allow_in_memory_fallback:
            raise ValueError(
                'allow_in_memory_fallback=true запрещён в production: durable-данные не должны уходить в память'
            )
        if self.is_production and self.auto_setup:
            raise ValueError('auto_setup=true запрещён в production: схему меняет отдельный release job')
