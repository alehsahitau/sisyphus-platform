"""Настройки внешнего объектного хранилища (префикс `STORAGE_`).

`backend=postgres` — объектный адаптер выключен, прикладные данные живут в
PostgreSQL. `backend=s3` подключает `S3ObjectStore` — опциональный адаптер-задел
под тяжёлые вложения; production по инварианту обязан использовать `s3`.
`allow_db_fallback` запрещён в production; отдельного БД-адаптера объектов нет.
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
        bucket: Приватный бакет объектов; публичный доступ запрещён.
        access_key: Access key; логируется только как секрет.
        secret_key: Secret key; в дамп конфига и логи не попадает.
        region: Регион подписи; SeaweedFS принимает `us-east-1`.
        addressing_style: Стиль адресации; `path` обязателен для S3-совместимых
            хранилищ без wildcard DNS.
        ca_path: Путь к CA для TLS-эндпоинта; `None` — системные корни.
    """

    env_name_prefix: ClassVar[str] = 'STORAGE_S3__'

    endpoint_url: str = ''
    bucket: str = 'sisyphus-files'
    access_key: SecretStr = SecretStr('')
    secret_key: SecretStr = SecretStr('')
    region: str = 'us-east-1'
    addressing_style: AddressingStyle = 'path'
    ca_path: str | None = None


class StorageConfig(BaseAppConfig):
    """Режим объектного хранилища и TTL объектов бакета.

    Attributes:
        backend: `postgres` — объектный адаптер выключен; `s3` — S3ObjectStore.
        ttl_days: Заявленный срок хранения исходных байтов пользователя; bucket lifecycle его не задаёт.
        allow_db_fallback: Запасной dev-флаг; в production запрещён.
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
