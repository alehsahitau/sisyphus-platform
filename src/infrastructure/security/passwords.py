"""Криптографическое хеширование паролей (`scrypt`)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from functools import lru_cache

__all__ = ['dummy_password_hash', 'hash_password', 'verify_password']

_SCRYPT_HASH_PARTS = 3


def hash_password(password: str, *, salt_hex: str | None = None) -> str:
    """Вычислить криптографический хеш пароля (`scrypt`) в формате `scrypt$<salt_hex>$<digest_hex>`."""
    salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode('utf-8'),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=32,
    )
    return f'scrypt${salt.hex()}${derived.hex()}'


def verify_password(password: str, password_hash: str) -> bool:
    """Проверить пароль против хеша `scrypt$<salt>$<digest>` за константное время."""
    parts = password_hash.split('$')
    if len(parts) != _SCRYPT_HASH_PARTS or parts[0] != 'scrypt':
        return False
    expected = hash_password(password, salt_hex=parts[1])
    return hmac.compare_digest(expected, password_hash)


@lru_cache(maxsize=1)
def dummy_password_hash() -> str:
    """Хеш случайного пароля для выравнивания времени ответа на неизвестный логин.

    Вычисляется один раз за процесс (~30 мс scrypt при первом обращении).
    """
    return hash_password(secrets.token_urlsafe(16))
