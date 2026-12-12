"""Защитные механизмы уровня инфраструктуры: хеширование паролей и анти-bruteforce.

Пакет держит только те ограничители, которые нужны прикладным сценариям через
порты (`src.application.identity.ports`). Политика (сколько попыток, окно,
блокировка, параметры `scrypt`) живёт в адаптере и не протекает в `application`.
"""

from src.infrastructure.security.login_throttle import InMemoryLoginThrottle
from src.infrastructure.security.passwords import dummy_password_hash, hash_password, verify_password

__all__ = [
    'InMemoryLoginThrottle',
    'dummy_password_hash',
    'hash_password',
    'verify_password',
]
