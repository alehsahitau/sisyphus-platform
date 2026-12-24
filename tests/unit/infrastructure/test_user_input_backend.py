"""Read-only backend `/input/`: листинг, текст/бинарник, path-safety и отказ записи."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from deepagents.backends.protocol import FILE_NOT_FOUND

from src.domain.user_storage import user_input_prefix
from src.infrastructure.storage.user_input_backend import InputFilesBackend

if TYPE_CHECKING:
    from collections.abc import Callable


class _Objects:
    """Минимальное объектное хранилище в памяти для теста `/input/`."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        self._objects = dict(objects)
        self.fail_get = False

    async def get(self, key: str) -> bytes | None:
        if self.fail_get:
            raise ConnectionError('s3 down')
        return self._objects.get(key)

    async def put(self, key: str, data: bytes, **_: Any) -> None:
        self._objects[key] = data

    async def delete(self, key: str) -> bool:
        return self._objects.pop(key, None) is not None

    async def delete_prefix(self, prefix: str) -> int:
        keys = [key for key in self._objects if key.startswith(prefix)]
        for key in keys:
            del self._objects[key]
        return len(keys)

    async def exists(self, key: str) -> bool:
        return key in self._objects


def _backend(
    objects: dict[str, bytes],
    *,
    list_keys: Callable[[str], Any] | None = None,
) -> tuple[InputFilesBackend, _Objects]:
    store = _Objects(objects)
    keys = list(objects)

    async def _list(prefix: str) -> list[str]:
        return [key for key in keys if key.startswith(prefix)]

    backend = InputFilesBackend(
        objects=store,
        user_id='u1',
        list_keys=list_keys if list_keys is not None else _list,
    )
    return backend, store


async def test_input_lists_reads_downloads_and_rejects_binary_text() -> None:
    root = user_input_prefix('u1')
    backend, _store = _backend(
        {
            f'{root}doc-1': 'Текст документа'.encode(),
            f'{root}doc-2': b'\xff\xfe\x00binary',
            f'{root}dir/doc-3': b'line1\nline2\n',
            'users/other/input/doc-9': b'foreign',
        }
    )

    root_entries = await backend.als('/')
    assert [entry['path'] for entry in root_entries.entries or []] == ['/dir/', '/doc-1', '/doc-2']
    dir_entries = await backend.als('/dir')
    assert [entry['path'] for entry in dir_entries.entries or []] == ['/dir/doc-3']

    page = await backend.aread('/doc-1')
    assert page.file_data is not None
    assert page.file_data['content'] == 'Текст документа\n'
    binary = await backend.aread('/doc-2')
    assert binary.error == 'binary_file'
    assert binary.file_data is None
    nested = await backend.aread('/dir/doc-3', offset=1, limit=1)
    assert nested.file_data is not None
    assert nested.file_data['content'] == 'line2\n'
    assert (await backend.aread('/missing')).error == FILE_NOT_FOUND

    matches = await backend.agrep('line2')
    assert [(item['path'], item['line']) for item in matches.matches or []] == [('/dir/doc-3', 2)]
    globbed = await backend.aglob('*.md')
    assert globbed.matches == []

    downloaded = await backend.adownload_files(['/doc-2', '/doc-1', '/missing'])
    assert downloaded[0].content == b'\xff\xfe\x00binary'
    assert downloaded[1].content == 'Текст документа'.encode()
    assert downloaded[2].error == FILE_NOT_FOUND


async def test_input_backend_is_read_only_and_path_safe() -> None:
    root = user_input_prefix('u1')
    backend, _store = _backend({f'{root}doc-1': b'text'})

    assert (await backend.awrite('/doc-1', 'x')).error
    assert (await backend.aedit('/doc-1', 'text', 'x')).error
    assert (await backend.adelete('/doc-1')).error
    assert (await backend.aupload_files([('/new', b'x')]))[0].error
    for bad in ('/../doc-1', '/a\\b', 'relative', '/./doc-1', '/x\x00'):
        assert (await backend.aread(bad)).error == 'invalid_path', bad
        assert (await backend.als(bad)).error == 'invalid_path', bad
    assert (await backend.aread('/')).error == 'invalid_path'
    assert (await backend.adownload_files(['/../doc-1']))[0].error == 'invalid_path'


async def test_input_without_listing_reads_known_file_and_reports_ls() -> None:
    root = user_input_prefix('u1')
    store = _Objects({f'{root}doc-1': b'text'})
    backend = InputFilesBackend(objects=store, user_id='u1')

    page = await backend.aread('/doc-1')
    assert page.file_data is not None
    assert page.file_data['content'] == 'text\n'
    assert (await backend.als('/')).error == 'input_listing_unavailable'
    assert (await backend.agrep('text')).error == 'input_listing_unavailable'
    store.fail_get = True
    assert (await backend.aread('/doc-1')).error == 'input_unavailable'
