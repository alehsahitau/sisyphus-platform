"""S3 content adapter файловой памяти: UTF-8, отсутствие ключа, пагинация."""

from __future__ import annotations

from typing import Any

import pytest
from botocore.exceptions import ClientError

from src.domain.user_storage import memory_object_key
from src.infrastructure.config.storage import StorageS3Config
from src.infrastructure.storage.memory_content_s3 import S3MemoryContentStore

_BUCKET = 'sisyphus-files'


def _config() -> StorageS3Config:
    """Параметры тестового бакета без сетевых обращений."""
    return StorageS3Config(
        endpoint_url='http://127.0.0.1:8333',
        bucket=_BUCKET,
        access_key='test-access',
        secret_key='test-secret',  # noqa: S106 - тестовый секрет
    )


def _client_error(code: str) -> ClientError:
    """Собрать ClientError с формой ответа S3."""
    return ClientError(
        {'Error': {'Code': code, 'Message': 'S3 error'}, 'ResponseMetadata': {'HTTPStatusCode': 404}},
        'Operation',
    )


class _Body:
    """Тело ответа `get_object` с обязательным `close`."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self.closed = False

    def read(self) -> bytes:
        return self._data

    def close(self) -> None:
        self.closed = True


class _Client:
    """Минимальный S3-клиент: объекты, ошибки и постраничный список."""

    def __init__(
        self,
        *,
        missing_code: str | None = None,
        pages: list[list[str]] | None = None,
    ) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.deleted: list[str] = []
        self.missing_code = missing_code
        self.pages = pages or []
        self.list_calls: list[dict[str, Any]] = []

    def put_object(self, **kwargs: Any) -> None:
        self.objects[str(kwargs['Key'])] = (bytes(kwargs['Body']), str(kwargs.get('ContentType', '')))

    def get_object(self, **kwargs: Any) -> dict[str, Any]:
        if self.missing_code is not None:
            raise _client_error(self.missing_code)
        key = str(kwargs['Key'])
        if key not in self.objects:
            raise _client_error('NoSuchKey')
        return {'Body': _Body(self.objects[key][0])}

    def delete_object(self, **kwargs: Any) -> None:
        self.deleted.append(str(kwargs['Key']))

    def get_paginator(self, name: str) -> Any:
        assert name == 'list_objects_v2'
        client = self

        class _Paginator:
            def paginate(self, **kwargs: Any) -> Any:
                client.list_calls.append(dict(kwargs))
                for page in client.pages:
                    yield {'Contents': [{'Key': key} for key in page], 'IsTruncated': False}

        return _Paginator()


def _store_with(client: _Client) -> S3MemoryContentStore:
    """Store с подменённым boto3-клиентом внутри общего S3ObjectStore."""
    store = S3MemoryContentStore(_config())
    store._objects._client = client
    return store


async def test_write_and_read_utf8_markdown() -> None:
    """Текст пишется UTF-8 с markdown content-type и читается обратно."""
    client = _Client()
    store = _store_with(client)
    key = memory_object_key('u1', 2, 'MEMORY.md')

    await store.write_content(key, '# Память\n')

    assert client.objects[key] == ('# Память\n'.encode(), 'text/markdown; charset=utf-8')
    assert await store.read_content(key) == '# Память\n'


async def test_missing_key_is_none_but_bucket_error_propagates() -> None:
    """NoSuchKey — `None`; NoSuchBucket — ошибка хранилища."""
    missing = _store_with(_Client(missing_code='NoSuchKey'))
    assert await missing.read_content('users/u1/memory/rev_1/MEMORY.md') is None

    bucket_missing = _store_with(_Client(missing_code='NoSuchBucket'))
    with pytest.raises(ClientError):
        await bucket_missing.read_content('users/u1/memory/rev_1/MEMORY.md')


async def test_delete_is_idempotent_by_key() -> None:
    """Удаление делегируется объектному store и возвращает факт существования."""
    client = _Client()
    store = _store_with(client)
    key = 'users/u1/inbox/note.md'
    client.objects[key] = (b'note', 'text/markdown; charset=utf-8')

    assert await store.delete(key) is True
    assert client.deleted == [key]


async def test_list_keys_paginates_pages() -> None:
    """Список ключей обходит все страницы `list_objects_v2`."""
    client = _Client(
        pages=[['users/u1/memory/rev_1/a.md', 'users/u1/memory/rev_1/b.md'], ['users/u1/memory/rev_1/c.md']]
    )
    store = _store_with(client)

    keys = await store.list_keys('users/u1/memory/rev_1/')

    assert keys == [
        'users/u1/memory/rev_1/a.md',
        'users/u1/memory/rev_1/b.md',
        'users/u1/memory/rev_1/c.md',
    ]
    assert client.list_calls == [{'Bucket': _BUCKET, 'Prefix': 'users/u1/memory/rev_1/'}]
