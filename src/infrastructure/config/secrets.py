"""Шифрование секретов в env-файлах: `enc:` поверх Fernet.

Модель угроз: файл стенда (`.env.local`, `.env.prod`, его копия в бэкапе или
дампе) не должен раскрывать ключи при утечке. Мастер-ключ живёт только в
окружении процесса (`APPLICATION_KEY`), поэтому шифротекст без него бесполезен.

Формат значения — `enc:<token>`. Значения без префикса читаются как есть, так
что переход постепенный и старые файлы продолжают работать.

Ключ выводится из `APPLICATION_KEY` через scrypt с постоянной солью приложения:
парольная фраза тоже подходит, а не только длинный случайный ключ. Вывод
кэшируется на процесс — KDF не повторяется на каждую конфигурацию.

Ограничение: это защита хранения, а не от захвата процесса. Пока приложение
работает, оно умеет расшифровывать секреты; ключ не попадает в файлы, логи и
дампы конфигурации.
"""

from __future__ import annotations

import base64
import hashlib
import os
from functools import lru_cache
from typing import TYPE_CHECKING

from cryptography.fernet import Fernet, InvalidToken

if TYPE_CHECKING:
    from collections.abc import MutableMapping

__all__ = [
    'APPLICATION_KEY_ENV',
    'ENCRYPTED_PREFIX',
    'SecretStorageError',
    'SecretsDecryptError',
    'SecretsKeyMissingError',
    'decrypt_environ',
    'decrypt_value',
    'encrypt_value',
    'is_encrypted',
    'looks_secret',
]

#: Защита от повторного входа: конструктор конфигурации вызывает расшифровку,
#: а сборка логов создаёт конфигурации. Флаг в списке — чтобы не держать
#: `global` и не зависеть от порядка импортов модуля.
_DECRYPT_GUARD: list[bool] = [False]

#: Переменная окружения с мастер-ключом. В файлы стенда не записывается.
APPLICATION_KEY_ENV = 'APPLICATION_KEY'

#: Маркер шифротекста в значении env-переменной.
ENCRYPTED_PREFIX = 'enc:'

#: Соль KDF: постоянная для приложения, меняется только вместе с форматом.
_KDF_SALT = b'sisyphus-secrets/v1'

#: Параметры scrypt: 16 MiB памяти, один поток — компромисс цены и стойкости.
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_MAXMEM = 64 * 1024 * 1024

#: Не шифруются: их читают compose, внешние контейнеры и тесты до загрузчика.
#: `POSTGRES_PASSWORD`, `PHOENIX_SQL_DATABASE_URL`, `SISYPHUS_TEST_DATABASE_URL`.
_NOT_SECRET_NAMES: frozenset[str] = frozenset(
    {'POSTGRES_PASSWORD', 'PHOENIX_SQL_DATABASE_URL', 'SISYPHUS_TEST_DATABASE_URL'}
)

#: Имена целиком, которые не ловятся суффиксом: JSON с ключами внутри.
_SECRET_EXACT: frozenset[str] = frozenset({'DATABASE_URL', 'PERSISTENCE_DSN', 'LLM_CUSTOM'})

#: Суффиксы секретных имён.
_SECRET_SUFFIXES: tuple[str, ...] = (
    '_API_KEY',
    '_TOKEN',
    '_SECRET',
    '_PASSWORD',
    '_PASS',
    '_DSN',
    '_DATABASE_URL',
)


class SecretStorageError(RuntimeError):
    """Секрет нельзя расшифровать: нет ключа или он не подходит."""


class SecretsKeyMissingError(SecretStorageError):
    """В окружении нет `APPLICATION_KEY`, а значение зашифровано."""


class SecretsDecryptError(SecretStorageError):
    """`APPLICATION_KEY` не подходит к шифротексту."""


def is_encrypted(value: str) -> bool:
    """Зашифровано ли значение."""
    return value.startswith(ENCRYPTED_PREFIX)


def looks_secret(name: str) -> bool:
    """Похоже ли имя переменной на секрет, который стоит шифровать.

    Правило по имени, а не по значению: скрипт не должен угадывать секрет по
    формату. Явные исключения — переменные, которые читают compose и тесты до
    нашего загрузчика.
    """
    normalized = name.strip().upper()
    if normalized in _NOT_SECRET_NAMES:
        return False
    return normalized in _SECRET_EXACT or normalized.endswith(_SECRET_SUFFIXES)


def encrypt_value(plaintext: str) -> str:
    """Зашифровать значение; уже зашифрованное возвращается без изменений."""
    if is_encrypted(plaintext):
        return plaintext
    token = _fernet().encrypt(plaintext.encode('utf-8')).decode('ascii')
    return f'{ENCRYPTED_PREFIX}{token}'


def decrypt_value(value: str, *, name: str = '') -> str:
    """Расшифровать значение; незашифрованное возвращается без изменений.

    Raises:
        SecretsKeyMissingError: В окружении нет `APPLICATION_KEY`.
        SecretsDecryptError: Ключ не подходит или шифротекст повреждён.
    """
    if not is_encrypted(value):
        return value
    label = name or 'значение'
    try:
        return _fernet().decrypt(value[len(ENCRYPTED_PREFIX) :].encode('ascii')).decode('utf-8')
    except SecretsKeyMissingError as exc:
        raise SecretsKeyMissingError(
            f'{label}: значение зашифровано, но {APPLICATION_KEY_ENV} не задан в окружении.'
        ) from exc
    except InvalidToken as exc:
        raise SecretsDecryptError(
            f'{label}: не удалось расшифровать значение — {APPLICATION_KEY_ENV} не подходит.'
        ) from exc


def decrypt_environ(environ: MutableMapping[str, str] | None = None) -> int:
    """Расшифровать `enc:`-значения окружения на месте.

    Вызывается на границе загрузки env-файлов и при сборке конфигурации:
    процессы получают шифротекст из файла или из compose, а дальше работают с
    открытыми значениями. Идемпотентна: после расшифровки префикса нет.

    Returns:
        Сколько значений было расшифровано.

    Raises:
        SecretsKeyMissingError: Есть шифротекст, но `APPLICATION_KEY` не задан.
        SecretsDecryptError: Ключ не подходит.
    """
    if _DECRYPT_GUARD[0]:
        # Без защиты повторный вход уходил бы в бесконечную рекурсию.
        return 0
    _DECRYPT_GUARD[0] = True
    try:
        target = environ if environ is not None else os.environ
        changed = 0
        for key, value in list(target.items()):
            if is_encrypted(value):
                target[key] = decrypt_value(value, name=key)
                changed += 1
        return changed
    finally:
        _DECRYPT_GUARD[0] = False


def application_key() -> str:
    """Вернуть мастер-ключ из окружения.

    Raises:
        SecretsKeyMissingError: Переменная не задана или пуста.
    """
    value = os.getenv(APPLICATION_KEY_ENV, '').strip()
    if not value:
        raise SecretsKeyMissingError(f'{APPLICATION_KEY_ENV} не задан: зашифрованные секреты недоступны.')
    return value


@lru_cache(maxsize=4)
def _fernet_key(master: str) -> bytes:
    """Вывести ключ Fernet из мастер-ключа через scrypt."""
    raw = hashlib.scrypt(
        master.encode('utf-8'),
        salt=_KDF_SALT,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=32,
        maxmem=_SCRYPT_MAXMEM,
    )
    return base64.urlsafe_b64encode(raw)


def _fernet() -> Fernet:
    """Собрать шифр текущего процесса.

    Raises:
        SecretsKeyMissingError: `APPLICATION_KEY` не задан.
    """
    return Fernet(_fernet_key(application_key()))
