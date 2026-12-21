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

if TYPE_CHECKING:
    from src.infrastructure.config import StorageS3Config

__all__ = ['S3ObjectStore']
#: Коды S3, которыми хранилище сообщает об отсутствии объекта.
_MISSING_CODES = frozenset({'NoSuchKey', 'NotFound', '404'})

#: HTTP-статус S3 для отсутствующего ключа.
_HTTP_NOT_FOUND = 404

#: Максимум ключей в одном `DeleteObjects` (ограничение S3 API).
_DELETE_BATCH = 1000


def _is_missing(exc: ClientError) -> bool:
    """Отличить отсутствие объекта/бакета от прочих ошибок S3.

    Отсутствующий бакет не считается «объекта нет»: это ошибка конфигурации,
    и её нельзя выдавать за истёкший TTL.
    """
    error = exc.response.get('Error', {})
    status = exc.response.get('ResponseMetadata', {}).get('HTTPStatusCode')
    return bool(str(error.get('Code', '')) in _MISSING_CODES or status == _HTTP_NOT_FOUND)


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
        verify: Any = True
        if self._config.ca_path and self._config.endpoint_url.lower().startswith('https://'):
            verify = self._config.ca_path
        return boto3.client(
            's3',
            endpoint_url=self._config.endpoint_url,
            aws_access_key_id=self._config.access_key.get_secret_value(),
            aws_secret_access_key=self._config.secret_key.get_secret_value(),
            region_name=self._config.region,
            config=BotoConfig(
                s3={'addressing_style': self._config.addressing_style},
                retries={'max_attempts': 3, 'mode': 'standard'},
                connect_timeout=3,
                read_timeout=15,
            ),
            verify=verify,
        )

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
        """Синхронное постраничное удаление префикса для `to_thread`."""
        paginator = self._get_client().get_paginator('list_objects_v2')
        deleted = 0
        for page in paginator.paginate(Bucket=self._config.bucket, Prefix=prefix):
            keys = [{'Key': item['Key']} for item in page.get('Contents', ())]
            for start in range(0, len(keys), _DELETE_BATCH):
                chunk = keys[start : start + _DELETE_BATCH]
                self._get_client().delete_objects(
                    Bucket=self._config.bucket,
                    Delete={'Objects': chunk, 'Quiet': True},
                )
                deleted += len(chunk)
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
