"""Доменные порты (Ports) — интерфейсы инверсии зависимостей (`typing.Protocol`)."""

from src.domain.ports.contracts import (
    ObjectStorePort,
    UserRepositoryPort,
)

__all__ = [
    'ObjectStorePort',
    'UserRepositoryPort',
]
