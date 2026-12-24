"""UTF-8 Markdown content plane файловой памяти поверх приватного S3.

Ключи приходят от домена и уже несут префикс пользователя; адаптер только
читает/пишет текст и удаляет по префиксу. Ошибки транспорта не глотаются.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.infrastructure.storage.object_store_s3 import S3ObjectStore

if TYPE_CHECKING:
    from src.infrastructure.config import StorageS3Config

__all__ = ['S3MemoryContentStore']

_MARKDOWN_CONTENT_TYPE = 'text/markdown; charset=utf-8'


class S3MemoryContentStore:
    """Реализация `MemoryContentPort` поверх boto3 S3."""

    def __init__(self, config: StorageS3Config) -> None:
        """Сохранить параметры подключения; клиент создаётся лениво."""
        self._objects = S3ObjectStore(config)

    async def read_content(self, key: str) -> str | None:
        """Прочитать UTF-8 текст; `None` — объекта нет."""
        data = await self._objects.get(key)
        if data is None:
            return None
        return data.decode('utf-8')

    async def write_content(self, key: str, text: str) -> None:
        """Записать UTF-8 Markdown целиком; ошибка транспорта пробрасывается."""
        await self._objects.put(
            key,
            text.encode('utf-8'),
            content_type=_MARKDOWN_CONTENT_TYPE,
        )

    async def delete(self, key: str) -> bool:
        """Удалить объект идемпотентно."""
        return await self._objects.delete(key)

    async def delete_prefix(self, prefix: str) -> int:
        """Удалить все объекты префикса постранично; вернуть число ключей."""
        return await self._objects.delete_prefix(prefix)

    async def list_keys(self, prefix: str) -> list[str]:
        """Вернуть ключи префикса постранично."""
        return await self._objects.list_keys(prefix)
