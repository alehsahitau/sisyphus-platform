"""S3-хранилище: отсутствие ключа не маскирует ошибку бакета, удаление сверяет батчи."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

from src.infrastructure.config.storage import StorageS3Config
from src.infrastructure.storage.object_store_s3 import ObjectStoreDeleteError, S3ObjectStore

_BUCKET = 'sisyphus-files'
_LOG_NAME = 'sisyphus.infrastructure.storage.object_store_s3'


def _config() -> StorageS3Config:
    """Параметры тестового бакета без сетевых обращений."""
    return StorageS3Config(
        endpoint_url='http://127.0.0.1:8333',
        bucket=_BUCKET,
        access_key='test-access',
        secret_key='test-secret',  # noqa: S106 - тестовый секрет
    )


def _stored_client(*, responder: object) -> S3ObjectStore:
    """Хранилище с подменённым клиентом для нестандартных ошибок S3."""
    store = S3ObjectStore(_config())
    store._client = responder
    return store


def _client_error(code: str, *, status: int = 404) -> ClientError:
    """Собрать ClientError с формой ответа S3."""
    return ClientError(
        {
            'Error': {'Code': code, 'Message': 'S3 error'},
            'ResponseMetadata': {'HTTPStatusCode': status},
        },
        'Operation',
    )


async def test_get_and_exists_treat_only_key_level_404_as_missing() -> None:
    """Stubber: NoSuchKey — отсутствие объекта, а NoSuchBucket пробрасывается."""
    store = S3ObjectStore(_config())
    client = store._get_client()
    stubber = Stubber(client)
    stubber.activate()
    stubber.add_client_error('get_object', service_error_code='NoSuchKey', http_status_code=404)
    stubber.add_client_error('head_object', service_error_code='NoSuchKey', http_status_code=404)

    assert await store.get('users/u/input/doc') is None
    assert await store.exists('users/u/input/doc') is False
    stubber.assert_no_pending_responses()

    class _BucketMissing:
        def get_object(self, **_: Any) -> Any:
            raise _client_error('NoSuchBucket')

        def head_object(self, **_: Any) -> Any:
            raise _client_error('NoSuchBucket')

        def delete_object(self, **_: Any) -> Any:
            raise _client_error('NoSuchBucket')

    failing = _stored_client(responder=_BucketMissing())
    with pytest.raises(ClientError):
        await failing.get('users/u/input/doc')
    with pytest.raises(ClientError):
        await failing.exists('users/u/input/doc')
    with pytest.raises(ClientError):
        await failing.delete('users/u/input/doc')


async def test_delete_returns_false_only_for_missing_key() -> None:
    """Удаление отсутствующего ключа идемпотентно; ошибка бакета не гасится."""
    store = S3ObjectStore(_config())
    client = store._get_client()
    stubber = Stubber(client)
    stubber.activate()
    stubber.add_response('delete_object', {}, expected_params={'Bucket': _BUCKET, 'Key': 'users/u/input/doc'})

    assert await store.delete('users/u/input/doc') is True
    stubber.assert_no_pending_responses()

    class _MissingKey:
        def delete_object(self, **_: Any) -> Any:
            raise _client_error('NoSuchKey')

    assert await _stored_client(responder=_MissingKey()).delete('users/u/input/missing') is False


async def test_delete_prefix_counts_every_batch() -> None:
    """Успешный `DeleteObjects` возвращает фактически удалённое число ключей."""
    store = S3ObjectStore(_config())
    client = store._get_client()
    keys = [f'users/u/input/doc-{index}' for index in range(1001)]
    first = [{'Key': key} for key in keys[:1000]]
    second = [{'Key': key} for key in keys[1000:]]
    stubber = Stubber(client)
    stubber.activate()
    stubber.add_response(
        'list_objects_v2',
        {'Contents': [{'Key': key} for key in keys], 'IsTruncated': False},
        expected_params={'Bucket': _BUCKET, 'Prefix': 'users/u/input/'},
    )
    stubber.add_response(
        'delete_objects',
        {'Deleted': first},
        expected_params={'Bucket': _BUCKET, 'Delete': {'Objects': first, 'Quiet': False}},
    )
    stubber.add_response(
        'delete_objects',
        {'Deleted': second},
        expected_params={'Bucket': _BUCKET, 'Delete': {'Objects': second, 'Quiet': False}},
    )

    removed = await store.delete_prefix('users/u/input/')

    assert removed == 1001
    stubber.assert_no_pending_responses()


async def test_delete_prefix_partial_errors_are_not_reported_as_success(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """HTTP 200 с `Errors` в `DeleteObjects` — явная ошибка, а не полный успех."""
    store = S3ObjectStore(_config())
    client = store._get_client()
    keys = [{'Key': 'users/u/input/doc-1'}, {'Key': 'users/u/input/doc-2'}]
    stubber = Stubber(client)
    stubber.activate()
    stubber.add_response(
        'list_objects_v2',
        {'Contents': [{'Key': item['Key']} for item in keys], 'IsTruncated': False},
        expected_params={'Bucket': _BUCKET, 'Prefix': 'users/u/input/'},
    )
    stubber.add_response(
        'delete_objects',
        {
            'Deleted': [{'Key': 'users/u/input/doc-1'}],
            'Errors': [
                {
                    'Key': 'users/u/input/doc-2',
                    'Code': 'AccessDenied',
                    'Message': 'Access Denied',
                }
            ],
        },
        expected_params={'Bucket': _BUCKET, 'Delete': {'Objects': keys, 'Quiet': False}},
    )

    with (
        caplog.at_level(logging.WARNING, logger=_LOG_NAME),
        pytest.raises(ObjectStoreDeleteError) as caught,
    ):
        await store.delete_prefix('users/u/input/')

    assert caught.value.failed == 1
    assert caught.value.error_codes == ('AccessDenied',)
    assert 'users/u/input/doc-2' not in str(caught.value)
    warnings = [record for record in caplog.records if record.name == _LOG_NAME]
    assert warnings
    assert warnings[-1].levelno == logging.WARNING
    assert getattr(warnings[-1], 'failed', None) == 1
    stubber.assert_no_pending_responses()


async def test_delete_prefix_requires_every_key_accounted_for() -> None:
    """Ответ без `Deleted`/`Errors` не принимается за удаление всего батча."""
    store = S3ObjectStore(_config())
    client = store._get_client()
    keys = [{'Key': 'users/u/input/doc-1'}, {'Key': 'users/u/input/doc-2'}]
    stubber = Stubber(client)
    stubber.activate()
    stubber.add_response(
        'list_objects_v2',
        {'Contents': [{'Key': item['Key']} for item in keys], 'IsTruncated': False},
        expected_params={'Bucket': _BUCKET, 'Prefix': 'users/u/input/'},
    )
    stubber.add_response(
        'delete_objects',
        {'Deleted': [{'Key': 'users/u/input/doc-1'}]},
        expected_params={'Bucket': _BUCKET, 'Delete': {'Objects': keys, 'Quiet': False}},
    )

    with pytest.raises(ObjectStoreDeleteError) as caught:
        await store.delete_prefix('users/u/input/')

    assert caught.value.failed == 1
    assert caught.value.error_codes == ('Unaccounted',)
    stubber.assert_no_pending_responses()


async def test_delete_prefix_without_deleted_confirmation_is_failure(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Пустой ответ `DeleteObjects` без `Deleted` и `Errors` не подтверждает удаление."""
    store = S3ObjectStore(_config())
    client = store._get_client()
    keys = [{'Key': 'users/u/input/doc-1'}, {'Key': 'users/u/input/doc-2'}]
    stubber = Stubber(client)
    stubber.activate()
    stubber.add_response(
        'list_objects_v2',
        {'Contents': [{'Key': item['Key']} for item in keys], 'IsTruncated': False},
        expected_params={'Bucket': _BUCKET, 'Prefix': 'users/u/input/'},
    )
    stubber.add_response(
        'delete_objects',
        {},
        expected_params={'Bucket': _BUCKET, 'Delete': {'Objects': keys, 'Quiet': False}},
    )

    with (
        caplog.at_level(logging.WARNING, logger=_LOG_NAME),
        pytest.raises(ObjectStoreDeleteError) as caught,
    ):
        await store.delete_prefix('users/u/input/')

    assert caught.value.failed == 2
    assert caught.value.error_codes == ('Unaccounted',)
    assert 'users/u/input/doc-1' not in str(caught.value)
    assert 'users/u/input/doc-2' not in str(caught.value)
    warnings = [record for record in caplog.records if record.name == _LOG_NAME]
    assert warnings
    assert getattr(warnings[-1], 'failed', None) == 2
    stubber.assert_no_pending_responses()


@pytest.mark.parametrize('code', ['NoSuchBucket', 'AccessDenied'])
def test_is_missing_rejects_bucket_and_permission_errors(code: str) -> None:
    """HTTP 404 без ключевого кода отсутствия объекта — ошибка хранилища."""
    from src.infrastructure.storage.object_store_s3 import _is_missing  # noqa: PLC0415 - точечная проверка классификатора

    assert _is_missing(_client_error(code, status=404)) is False
    assert _is_missing(_client_error('NoSuchKey', status=404)) is True
    assert _is_missing(_client_error('404', status=404)) is True
    assert _is_missing(_client_error('NotFound', status=404)) is True
    assert _is_missing(_client_error('NoSuchBucket', status=200)) is False
