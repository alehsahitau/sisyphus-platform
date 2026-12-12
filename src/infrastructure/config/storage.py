"""Настройки внешнего объектного хранилища тяжёлых байтов (префикс `STORAGE_`).

`backend=postgres` хранит байты в `app.resume_documents.content` — прежнее
поведение разработки. `backend=s3` выносит только исходные байты в приватный
S3-совместимый бакет; текст, метаданные, варианты и чекпоинты остаются в
PostgreSQL. Production обязан использовать `s3`: байты пользователя не должны
жить в базе дольше TTL и удаляться вместе с объектом.

`allow_db_fallback` разрешает записать байты в БД при недоступном S3 — только
для локального стенда. В production флаг запрещён: молчаливая подмена хранилища
скрыла бы недоступность объектного слоя.
"""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import Field, SecretStr

from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection

#: Допустимые форматы адресации S3: path-style обязателен для SeaweedFS.
AddressingStyle = Literal['path', 'virtual', 'auto']


class StorageS3Config(ConfigSection):
    """Подключение к приватному S3-совместимому бакету.

    Attributes:
        endpoint_url: Адрес S3 API (например, `http://seaweedfs:8333`).
        bucket: Приватный бакет исходных байтов; публичный доступ запрещён.
        access_key: Access key; логируется только как секрет.
        secret_key: Secret key; в дамп конфига и логи не попадает.
        region: Регион подписи; SeaweedFS принимает `us-east-1`.
        addressing_style: Стиль адресации; `path` обязателен для S3-совместимых
            хранилищ без wildcard DNS.
        ca_path: Путь к CA для TLS-эндпоинта; `None` — системные корни.
    """

    endpoint_url: str = ''
    bucket: str = 'sisyphus-files'
    access_key: SecretStr = SecretStr('')
    secret_key: SecretStr = SecretStr('')
    region: str = 'us-east-1'
    addressing_style: AddressingStyle = 'path'
    ca_path: str | None = None


class StorageConfig(BaseAppConfig):
    """Куда писать исходные байты и когда их удалять.

    Attributes:
        backend: `postgres` — байты в БД (dev); `s3` — внешнее хранилище.
        ttl_days: Срок жизни исходных байтов; после него sweeper удаляет объект
            и обнуляет payload, оставляя текст.
        allow_db_fallback: Запасная запись байтов в БД при недоступном S3.
        s3: Параметры подключения к объектному хранилищу.
    """

    model_config = BaseAppConfig.build_config(env_prefix='STORAGE_')
    config_files: ClassVar[tuple[str, ...]] = ('config/storage.toml',)
    # Access key — идентификатор, но в дампе конфига он так же не нужен, как ключ.
    secret_field_names: ClassVar[frozenset[str]] = BaseAppConfig.secret_field_names | {'access_key'}

    backend: Literal['postgres', 's3'] = 'postgres'
    ttl_days: int = Field(default=3, ge=1, le=30)
    allow_db_fallback: bool = False
    s3: StorageS3Config = Field(default_factory=StorageS3Config)

    def check_invariants(self) -> None:
        """Запретить production-конфигурацию, которая теряет байты.

        Raises:
            ValueError: Prod без S3, prod с fallback в БД или S3 без кредов.
        """
        if self.is_production and self.backend != 's3':
            raise ValueError('в production STORAGE_BACKEND должен быть s3: байты не хранятся в БД')
        if self.is_production and self.allow_db_fallback:
            raise ValueError('в production STORAGE_ALLOW_DB_FALLBACK запрещён')
        if self.backend == 's3':
            missing: list[str] = []
            if not self.s3.endpoint_url.strip():
                missing.append('STORAGE_S3__ENDPOINT_URL')
            if not self.s3.access_key.get_secret_value().strip():
                missing.append('STORAGE_S3__ACCESS_KEY')
            if not self.s3.secret_key.get_secret_value().strip():
                missing.append('STORAGE_S3__SECRET_KEY')
            if missing:
                raise ValueError(f'backend=s3 требует {", ".join(missing)}')


__all__ = ['AddressingStyle', 'StorageConfig', 'StorageS3Config']
