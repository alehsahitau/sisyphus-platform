"""Настройки персистентности LangGraph (`AsyncPostgresSaver`, `AsyncPostgresStore`)."""

from __future__ import annotations

from typing import ClassVar
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

from pydantic import Field, SecretStr

from src.agent_core.persistence.schema import LANGGRAPH_SCHEMA, LANGGRAPH_SEARCH_PATH
from src.infrastructure.config import BaseAppConfig, ConfigSection
from src.infrastructure.config.env import resolve_env_value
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

    Читает `config/persistence.prod.toml` и переменные `PERSISTENCE_*` (а также
    подхватывает `DATABASE_URL`, если `PERSISTENCE_DSN` не задан явно),
    автоматически нормализуя схему драйвера `postgresql+asyncpg://` в
    совместимый с `psycopg` формат `postgresql://` и выставляя `search_path`.
    Схема LangGraph зафиксирована (`langgraph`): поля настройки схемы и
    соответствующего env-флага нет.

    Attributes:
        dsn: Строка подключения к PostgreSQL.
        auto_setup: Запускать ли `.setup()` при инициализации. В production
            выключается оверлеем `config/persistence.prod.toml`: схему меняет
            release-job, а не UI/worker.
        pool: Настройки пула соединений `psycopg_pool`; `prepared_statements=false`
            нужно для PgBouncer без поддержки server-side prepared statements.
    """

    config_files: ClassVar[tuple[str, ...]] = ('config/persistence.toml',)
    model_config = BaseAppConfig.build_config(env_prefix='PERSISTENCE_')

    dsn: SecretStr | None = Field(default=None)
    auto_setup: bool = True
    pool: PostgresPoolSection = Field(default_factory=PostgresPoolSection)

    def resolved_raw_dsn(self) -> str:
        """Вернуть исходный DSN из `PERSISTENCE_DSN` или `DATABASE_URL`.

        `PERSISTENCE_DSN` уже прошёл источники `BaseAppConfig` и расшифровку
        `enc:`; запасной `DATABASE_URL` читается тем же resolver'ом (процесс →
        dotenv стенда → расшифровка), поэтому не теряется без `load_env_file`.

        Returns:
            Строка подключения к PostgreSQL.

        Raises:
            ValueError: Если не задан ни `PERSISTENCE_DSN`, ни `DATABASE_URL`.
            SecretsKeyMissingError: `DATABASE_URL` зашифрован, но нет `APPLICATION_KEY`.
            SecretsDecryptError: `APPLICATION_KEY` не подходит к `DATABASE_URL`.
        """
        if self.dsn is not None and self.dsn.get_secret_value().strip():
            return self.dsn.get_secret_value().strip()
        env_url = resolve_env_value(
            'DATABASE_URL',
            base_dir=self.env_base_dir,
            use_dotenv=bool(self.env_files),
        ).strip()
        if env_url:
            return env_url
        raise ValueError(
            'Не задан DSN для PostgreSQL: укажите PERSISTENCE_DSN или DATABASE_URL '
            'либо выполните `make env` — он создаст environment/.env.local из шаблона'
        )

    def psycopg_conninfo(self) -> str:
        """Собрать conninfo для `psycopg` с нормализацией драйвера и `search_path`.

        Преобразует `postgresql+asyncpg://` или `postgres+psycopg://` в стандартный
        URI `postgresql://` и добавляет `-c search_path=langgraph,public`, чтобы
        `AsyncPostgresSaver` и `AsyncPostgresStore` работали в единственной
        канонической схеме LangGraph.

        Returns:
            Валидный URI для `psycopg` / `AsyncConnectionPool`.
        """
        raw = self.resolved_raw_dsn()
        parsed = urlparse(raw)
        scheme = parsed.scheme.split('+', maxsplit=1)[0]
        if scheme == 'postgres':
            scheme = 'postgresql'

        query_params = dict(parse_qsl(parsed.query, keep_blank_values=True))
        search_opt = f'-c search_path={LANGGRAPH_SEARCH_PATH}'
        existing_opts = query_params.get('options', '').strip()
        if 'search_path' in existing_opts:
            # DSN сильнее конфига: молча подменять чужой search_path нельзя,
            # иначе схема LangGraph окажется не там, где ожидает runtime.
            _log.warning(
                'search_path из DSN имеет приоритет над фиксированной схемой LangGraph',
                extra={'schema': LANGGRAPH_SCHEMA},
            )
        else:
            query_params['options'] = f'{existing_opts} {search_opt}'.strip()

        # `quote_via=quote`: libpq не декодирует `+` как пробел, поэтому стандартный
        # `urlencode` ломает `options` (`-c+search_path` → параметр `+search_path`).
        return urlunparse(parsed._replace(scheme=scheme, query=urlencode(query_params, quote_via=quote)))

    def check_invariants(self) -> None:
        """Проверить согласованность параметров пула и production-политику.

        Raises:
            ValueError: Если `min_size > max_size` или в production разрешён
                runtime-DDL (`auto_setup`).
        """
        if self.pool.min_size > self.pool.max_size:
            raise ValueError(
                f'pool.min_size={self.pool.min_size} не может превышать pool.max_size={self.pool.max_size}'
            )
        if self.is_production and self.auto_setup:
            raise ValueError('auto_setup=true запрещён в production: схему меняет отдельный release job')
