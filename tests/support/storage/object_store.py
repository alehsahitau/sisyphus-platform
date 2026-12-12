"""In-memory реализация `ObjectStorePort` для unit-тестов.

Хранит байты в процессе и позволяет смоделировать недоступность S3: контракт
fail-closed проверяется на поведении вызывающего кода, а не на реальном
сетевом отказе.
"""

from __future__ import annotations


class InMemoryObjectStore:
    """Объектное хранилище без сети: ключ → байты и метаданные."""

    def __init__(self, *, fail_put: bool = False, fail_delete: bool = False) -> None:
        """Инициализировать пустое хранилище; флаги включают отказ операций."""
        self._objects: dict[str, bytes] = {}
        self._metadata: dict[str, tuple[str, str]] = {}
        self._fail_put = fail_put
        self._fail_delete = fail_delete
        self.put_calls: list[str] = []
        self.delete_calls: list[str] = []
        self.delete_prefix_calls: list[str] = []

    async def put(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = 'application/octet-stream',
        sha256: str = '',
    ) -> None:
        """Положить объект; при `fail_put` имитировать недоступность хранилища."""
        if self._fail_put:
            raise RuntimeError('object store недоступен')
        self.put_calls.append(key)
        self._objects[key] = data
        self._metadata[key] = (content_type, sha256)

    async def get(self, key: str) -> bytes | None:
        """Вернуть байты объекта либо `None`, если объекта нет."""
        return self._objects.get(key)

    async def delete(self, key: str) -> bool:
        """Удалить объект идемпотентно; вернуть факт существования."""
        if self._fail_delete:
            raise RuntimeError('object store недоступен')
        self.delete_calls.append(key)
        return self._objects.pop(key, None) is not None

    async def delete_prefix(self, prefix: str) -> int:
        """Удалить все объекты с префиксом; вернуть число удалённых."""
        if self._fail_delete:
            raise RuntimeError('object store недоступен')
        self.delete_prefix_calls.append(prefix)
        keys = [key for key in self._objects if key.startswith(prefix)]
        for key in keys:
            self._objects.pop(key, None)
        return len(keys)

    async def exists(self, key: str) -> bool:
        """Проверить наличие объекта без чтения байтов."""
        return key in self._objects

    def keys(self) -> set[str]:
        """Вернуть все ключи хранилища (для проверок)."""
        return set(self._objects)

    def metadata(self, key: str) -> tuple[str, str] | None:
        """Вернуть `(content_type, sha256)` объекта для проверок."""
        return self._metadata.get(key)
