"""Внешнее S3-совместимое объектное хранилище пользовательских объектов."""

from src.infrastructure.storage.memory_content_s3 import S3MemoryContentStore
from src.infrastructure.storage.object_store_s3 import S3ObjectStore

__all__ = ['S3MemoryContentStore', 'S3ObjectStore']
