"""Приватное S3-совместимое хранилище для байтов, которые не должны жить в БД.

Клиент boto3 создаётся лениво и вызывается из рабочего потока: сетевой вызов
не блокирует event loop. Ошибки не глотаются — недоступное хранилище означает
отказ загрузки, а не тихую подмену. Ключи и креды не логируются.
"""

from __future__ import annotations

import asyncio
import threading
from typing import TYPE_CHECKING, Any

import boto3
from botocore.client import Config as BotoConfig
from botocore.exceptions import ClientError

from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from src.infrastructure.config import StorageS3Config

_log = get_logger(__name__)

__all__ = [
    'ObjectStoreDeleteError',
    'S3ObjectStore',
    'build_s3_client',
]

#: Таймауты и повторы S3-клиента по умолчанию (секунды/попытки).
DEFAULT_CONNECT_TIMEOUT = 3.0
DEFAULT_READ_TIMEOUT = 15.0
DEFAULT_MAX_ATTEMPTS = 3

#: Коды S3, которыми хранилище сообщает об отсутствии именно объекта.
_MISSING_CODES = frozenset({'NoSuchKey', 'NotFound', '404'})

#: Максимум ключей в одном `DeleteObjects` (ограничение S3 API).
_DELETE_BATCH = 1000


class ObjectStoreDeleteError(RuntimeError):
    """Частичное удаление префикса в объектном хранилище.

    Атрибуты не содержат ключей: ключ включает пользовательский путь, а
    `failed`/`error_codes` достаточны для диагностики и повтора очистки.
    """

    def __init__(self, *, failed: int, error_codes: tuple[str, ...]) -> None:
        """Зафиксировать число неудалённых объектов и коды ошибок S3."""
        codes = ', '.join(error_codes) or 'unknown'
        super().__init__(f'не удалось удалить объектов: {failed} ({codes})')
        self.failed = failed
        self.error_codes = error_codes


def build_s3_client(
    s3: StorageS3Config,
    *,
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT,
    read_timeout: float = DEFAULT_READ_TIMEOUT,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> Any:
    """Собрать boto3 S3-клиент из общей секции `StorageS3Config`.

    Один builder для приложения и ops-скриптов (`storage_init`/`storage_probe`):
    style адресации, CA, креды, регион и повторы не расходятся. CA применяется
    только к `https://` endpoint; для `http://` проверка сертификата остаётся
    системной (True), как и раньше.
    """
    verify: Any = True
    if s3.ca_path and s3.endpoint_url.lower().startswith('https://'):
        verify = s3.ca_path
    return boto3.client(
        's3',
        endpoint_url=s3.endpoint_url,
        aws_access_key_id=s3.access_key.get_secret_value(),
        aws_secret_access_key=s3.secret_key.get_secret_value(),
        region_name=s3.region,
        config=BotoConfig(
            s3={'addressing_style': s3.addressing_style},
            signature_version='s3v4',
            retries={'max_attempts': max_attempts, 'mode': 'standard'},
            connect_timeout=connect_timeout,
            read_timeout=read_timeout,
        ),
        verify=verify,
    )


def _is_missing(exc: ClientError) -> bool:
    """Отличить отсутствие объекта от ошибки бакета или доступа.

    Отсутствующий бакет (`NoSuchBucket`) и отказ прав — ошибка конфигурации
    или хранилища, а не истёкший TTL, поэтому HTTP 404 без ключевого кода
    отсутствия объекта не считается `None`/`False`.
    """
    error = exc.response.get('Error', {})
    code = str(error.get('Code', '')).strip() if isinstance(error, dict) else ''
    return code in _MISSING_CODES


class S3ObjectStore:
    """Реализация `ObjectStorePort` поверх boto3 S3.

    Клиент один на процесс: boto3-клиент потокобезопасен для API-вызовов, а
    `asyncio.to_thread` уводит блокирующий I/O из event loop.
    """

    def __init__(self, config: StorageS3Config) -> None:
        """Сохранить параметры подключения; клиент создаётся при первом вызове."""
        self._config = config
        self._client: Any | None = None
        self._client_lock = threading.Lock()

    def _get_client(self) -> Any:
        """Вернуть ленивый boto3-клиент, создав его один раз."""
        with self._client_lock:
            if self._client is None:
                self._client = self._build_client()
            return self._client

    def _build_client(self) -> Any:
        """Собрать клиент с path-style адресацией и короткими таймаутами."""
        return build_s3_client(self._config)

    async def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = 'application/octet-stream',
        sha256: str = '',
    ) -> None:
        """Записать объект целиком; ошибка транспорта пробрасывается."""
        await asyncio.to_thread(self._put_sync, key, data, content_type, sha256)

    def _put_sync(self, key: str, data: bytes, content_type: str, sha256: str) -> None:
        """Синхронная запись объекта для `to_thread`."""
        extra: dict[str, Any] = {'ContentType': content_type or 'application/octet-stream'}
        if sha256:
            # Контрольная сумма нужна для сверки backfill'а, но не заменяет его.
            extra['Metadata'] = {'sha256': sha256}
        self._get_client().put_object(Bucket=self._config.bucket, Key=key, Body=data, **extra)

    async def get(self, key: str) -> bytes | None:
        """Вернуть байты объекта; `None` — объекта нет (в том числе по TTL)."""
        return await asyncio.to_thread(self._get_sync, key)

    def _get_sync(self, key: str) -> bytes | None:
        """Синхронное чтение объекта для `to_thread`."""
        try:
            response = self._get_client().get_object(Bucket=self._config.bucket, Key=key)
        except ClientError as exc:
            if _is_missing(exc):
                return None
            raise
        body = response['Body']
        try:
            return bytes(body.read())
        finally:
            body.close()

    async def delete(self, key: str) -> bool:
        """Удалить объект идемпотентно."""
        return await asyncio.to_thread(self._delete_sync, key)

    def _delete_sync(self, key: str) -> bool:
        """Синхронное удаление объекта для `to_thread`."""
        try:
            self._get_client().delete_object(Bucket=self._config.bucket, Key=key)
        except ClientError as exc:
            if _is_missing(exc):
                return False
            raise
        return True

    async def delete_prefix(self, prefix: str) -> int:
        """Удалить все объекты префикса постранично; вернуть число ключей."""
        return await asyncio.to_thread(self._delete_prefix_sync, prefix)

    def _delete_prefix_sync(self, prefix: str) -> int:
        """Синхронное постраничное удаление префикса для `to_thread`.

        `DeleteObjects` вызывается с `Quiet=False`: успешный ключ обязан быть
        подтверждён в `Deleted`. `Errors`, отсутствие `Deleted` или ключ вне
        подтверждения считаются неуспехом; после обработки остальных батчей
        поднимается `ObjectStoreDeleteError`.
        """
        client = self._get_client()
        paginator = client.get_paginator('list_objects_v2')
        deleted = 0
        failed = 0
        error_codes: set[str] = set()
        for page in paginator.paginate(Bucket=self._config.bucket, Prefix=prefix):
            keys = [{'Key': item['Key']} for item in page.get('Contents', ())]
            for start in range(0, len(keys), _DELETE_BATCH):
                chunk = keys[start : start + _DELETE_BATCH]
                requested = {str(item['Key']) for item in chunk}
                response = client.delete_objects(
                    Bucket=self._config.bucket,
                    Delete={'Objects': chunk, 'Quiet': False},
                )
                errors = _response_items(response.get('Errors'))
                failed_here = len(errors)
                error_keys: set[str] = set()
                for item in errors:
                    if isinstance(item, dict):
                        code = str(item.get('Code', '')).strip() or 'Unknown'
                        key = item.get('Key')
                        if isinstance(key, str):
                            error_keys.add(key)
                    else:
                        code = 'Unknown'
                    error_codes.add(code)
                deleted_keys = {
                    str(item['Key'])
                    for item in _response_items(response.get('Deleted'))
                    if isinstance(item, dict) and isinstance(item.get('Key'), str)
                }
                confirmed = (deleted_keys - error_keys) & requested
                accounted = confirmed | (error_keys & requested)
                unaccounted = requested - accounted
                deleted += len(confirmed)
                if unaccounted:
                    failed_here += len(unaccounted)
                    error_codes.add('Unaccounted')
                failed += failed_here
        if failed:
            codes = tuple(sorted(error_codes))
            _log.warning(
                's3: префикс удалён не полностью',
                extra={'failed': failed, 'deleted': deleted, 'error_codes': list(codes)},
            )
            raise ObjectStoreDeleteError(failed=failed, error_codes=codes)
        return deleted

    async def exists(self, key: str) -> bool:
        """Проверить наличие объекта через `head_object`."""
        return await asyncio.to_thread(self._exists_sync, key)

    def _exists_sync(self, key: str) -> bool:
        """Синхронная проверка наличия для `to_thread`."""
        try:
            self._get_client().head_object(Bucket=self._config.bucket, Key=key)
        except ClientError as exc:
            if _is_missing(exc):
                return False
            raise
        return True

    async def list_keys(self, prefix: str) -> list[str]:
        """Вернуть ключи префикса постранично (только имена, без тела)."""
        return await asyncio.to_thread(self._list_keys_sync, prefix)

    def _list_keys_sync(self, prefix: str) -> list[str]:
        """Синхронный обход страниц `list_objects_v2` для `to_thread`."""
        client = self._get_client()
        paginator = client.get_paginator('list_objects_v2')
        keys: list[str] = []
        for page in paginator.paginate(Bucket=self._config.bucket, Prefix=prefix):
            for item in page.get('Contents', ()):
                key = item.get('Key') if isinstance(item, dict) else None
                if isinstance(key, str):
                    keys.append(key)
        return keys


def _response_items(value: Any) -> list[Any]:
    """Вернуть список элементов ответа `DeleteObjects`, игнорируя пустые поля."""
    return value if isinstance(value, list) else []
