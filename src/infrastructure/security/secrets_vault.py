"""Envelope-шифрование Secret Vault: AES-256-GCM, KEK из env и ротация.

Формат конверта:
    * значение шифруется случайным 32-байтным DEK (AES-256-GCM) с 12-байтным
      nonce и AAD строки;
    * DEK оборачивается активным KEK (AES-256-GCM) с отдельным 12-байтным
      nonce и тем же AAD; в `wrapped_dek` лежит `wrap_nonce || wrapped_dek`;
    * `kek_version` хранится отдельно, чтобы ротация перевыпускала только
      обёртку DEK, не меняя шифротекст значения.

KEK читается из окружения: `SISYPHUS_SECRETS_KEK_V<N>` — base64 32 байта
(допускается также 64 hex-символа), активная версия — `SISYPHUS_SECRETS_KEK_ACTIVE`
или поле конфигурации. Сообщения ошибок называют переменную/версию, но не
значение ключа и не открытый секрет. Внешний KMS подключается через
`KekProvider`; заглушка `KmsKekProvider` сетевых вызовов не делает.
"""

from __future__ import annotations

import base64
import os
import re
from typing import TYPE_CHECKING, Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from src.application.secrets.ports import SealedSecret
from src.domain.secrets_vault import (
    SecretVaultDecryptError,
    SecretVaultKeyError,
    SecretVaultValidationError,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'DEK_BYTES',
    'KEK_ACTIVE_ENV',
    'KEK_BYTES',
    'KEK_ENV_PREFIX',
    'NONCE_BYTES',
    'WRAPPED_DEK_BYTES',
    'EnvKekProvider',
    'EnvelopeSecretCipher',
    'KekProvider',
    'KmsKekProvider',
    'kek_env_name',
    'parse_kek_value',
    'rewrap_sealed',
    'rewrap_wrapped_dek',
]

#: Префикс имён env-ключей KEK: `SISYPHUS_SECRETS_KEK_V1`, `..._V2`.
KEK_ENV_PREFIX = 'SISYPHUS_SECRETS_KEK_V'

#: Переменная с активной версией KEK; перекрывает поле конфигурации.
KEK_ACTIVE_ENV = 'SISYPHUS_SECRETS_KEK_ACTIVE'

#: Размер KEK и DEK: AES-256.
KEK_BYTES = 32
DEK_BYTES = 32

#: Размер nonce AES-GCM: 12 байт.
NONCE_BYTES = 12

#: Размер тега AES-GCM: 16 байт.
TAG_BYTES = 16

#: `wrap_nonce || wrapped_dek` (12 + 32 + 16) = 60 байт.
WRAPPED_DEK_BYTES = NONCE_BYTES + DEK_BYTES + TAG_BYTES

#: Длина hex-представления 32-байтного ключа.
_HEX_KEK_CHARS = KEK_BYTES * 2

_BASE64_PATTERN = re.compile(r'^[A-Za-z0-9+/]+={0,2}$')
_HEX_DIGITS = frozenset('0123456789abcdefABCDEF')


class KekProvider(Protocol):
    """Интерфейс провайдера KEK: env сейчас, внешний KMS в будущем."""

    def active_version(self) -> int:
        """Вернуть активную версию KEK."""
        ...

    def get_kek(self, version: int) -> bytes:
        """Вернуть 32-байтный KEK указанной версии."""
        ...

    def available_versions(self) -> tuple[int, ...]:
        """Вернуть известные провайдеру версии KEK."""
        ...


def kek_env_name(version: int) -> str:
    """Собрать имя env-переменной KEK версии.

    Raises:
        SecretVaultKeyError: Версия не является положительным целым.
    """
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise SecretVaultKeyError('Версия KEK должна быть положительным целым.')
    return f'{KEK_ENV_PREFIX}{version}'


def parse_kek_value(raw: str, *, env_name: str) -> bytes:
    """Разобрать KEK из base64 (32 байта) или 64 hex-символов.

    Raises:
        SecretVaultKeyError: Значение пустое, не декодируется или не равно
            32 байтам; текст ошибки не раскрывает сам ключ.
    """
    value = raw.strip()
    if not value:
        raise SecretVaultKeyError(f'{env_name} не задан: KEK Secret Vault недоступен.')
    if _BASE64_PATTERN.fullmatch(value) and len(value) % 4 == 0:
        decoded = base64.b64decode(value, validate=True)
        if len(decoded) == KEK_BYTES:
            return decoded
    if len(value) == _HEX_KEK_CHARS and all(char in _HEX_DIGITS for char in value):
        hex_decoded = bytes.fromhex(value)
        if len(hex_decoded) == KEK_BYTES:
            return hex_decoded
    raise SecretVaultKeyError(f'{env_name}: ожидается base64-ключ длиной 32 байта (или 64 hex-символа).')


class EnvKekProvider:
    """KEK из окружения процесса или переданного снимка env."""

    def __init__(self, *, active_version: int = 1, env: Mapping[str, str] | None = None) -> None:
        """Зафиксировать версию из конфигурации и источник env.

        Args:
            active_version: Версия из `SecretsVaultConfig`; используется, если
                `SISYPHUS_SECRETS_KEK_ACTIVE` в окружении не задана.
            env: Снимок окружения (тесты); по умолчанию `os.environ`.
        """
        if not isinstance(active_version, int) or isinstance(active_version, bool) or active_version < 1:
            raise SecretVaultKeyError('Версия KEK должна быть положительным целым.')
        self._default_active = active_version
        self._env = env

    def _mapping(self) -> Mapping[str, str]:
        """Вернуть источник env, не фиксируя `os.environ` на импорте."""
        return os.environ if self._env is None else self._env

    def active_version(self) -> int:
        """Вернуть активную версию: env-переменная сильнее конфигурации.

        Raises:
            SecretVaultKeyError: Значение `SISYPHUS_SECRETS_KEK_ACTIVE` не
                положительное целое.
        """
        raw = self._mapping().get(KEK_ACTIVE_ENV, '').strip()
        if not raw:
            return self._default_active
        try:
            version = int(raw)
        except ValueError as exc:
            raise SecretVaultKeyError(f'{KEK_ACTIVE_ENV}: ожидается положительное целое.') from exc
        if version < 1:
            raise SecretVaultKeyError(f'{KEK_ACTIVE_ENV}: ожидается положительное целое.')
        return version

    def get_kek(self, version: int) -> bytes:
        """Прочитать и провалидировать KEK указанной версии.

        Raises:
            SecretVaultKeyError: Переменная отсутствует или ключ некорректен.
        """
        name = kek_env_name(version)
        raw = self._mapping().get(name, '')
        return parse_kek_value(raw, env_name=name)

    def available_versions(self) -> tuple[int, ...]:
        """Вернуть версии, для которых в env есть непустой ключ."""
        versions: set[int] = set()
        for name, raw in self._mapping().items():
            if not name.startswith(KEK_ENV_PREFIX) or not raw.strip():
                continue
            suffix = name[len(KEK_ENV_PREFIX) :]
            if suffix.isdigit() and int(suffix) >= 1:
                versions.add(int(suffix))
        return tuple(sorted(versions))

    def validate_active_kek(self) -> int:
        """Проверить активную версию и наличие валидного ключа (fail-closed).

        Вызывается границей запуска/preflight после подключения Secret Vault;
        без валидного KEK не возвращает версию, а поднимает типизированную
        ошибку без значения ключа.

        Returns:
            Активная версия KEK.

        Raises:
            SecretVaultKeyError: Активная версия не задана или ключ невалиден.
        """
        version = self.active_version()
        self.get_kek(version)
        return version


class KmsKekProvider:
    """Заглушка интерфейса внешнего KMS: сетевых вызовов не выполняет.

    Подключение KMS — отдельное решение и отдельный адаптер; эта заглушка не
    должна случайно начать читать сеть или подменять KEK константой.
    """

    def __init__(self, *, key_ref: str = '') -> None:
        """Сохранить ссылку на ключ для будущего адаптера без обращения к KMS."""
        self._key_ref = key_ref

    def active_version(self) -> int:
        """Отказать: KMS-провайдер не подключён."""
        raise SecretVaultKeyError('KMS-провайдер KEK не подключён.')

    def get_kek(self, version: int) -> bytes:
        """Отказать: KMS-провайдер не подключён."""
        del version
        raise SecretVaultKeyError('KMS-провайдер KEK не подключён.')

    def available_versions(self) -> tuple[int, ...]:
        """Отказать: KMS-провайдер не подключён."""
        raise SecretVaultKeyError('KMS-провайдер KEK не подключён.')


class EnvelopeSecretCipher:
    """AES-256-GCM конверт поверх `KekProvider`."""

    def __init__(self, *, kek_provider: KekProvider) -> None:
        """Привязать шифр к провайдеру KEK."""
        self._kek_provider = kek_provider

    def wrap(self, plaintext: str, *, aad: bytes) -> SealedSecret:
        """Зашифровать значение новым DEK и обернуть DEK активным KEK."""
        if not isinstance(plaintext, str):
            raise SecretVaultValidationError('Значение секрета должно быть строкой.')
        aad_bytes = _require_aad(aad)
        version = self._kek_provider.active_version()
        kek = self._kek_provider.get_kek(version)
        _require_key_length(kek, label=f'KEK v{version}')
        dek = os.urandom(DEK_BYTES)
        nonce = os.urandom(NONCE_BYTES)
        ciphertext = AESGCM(dek).encrypt(nonce, plaintext.encode('utf-8'), aad_bytes)
        wrap_nonce = os.urandom(NONCE_BYTES)
        wrapped = AESGCM(kek).encrypt(wrap_nonce, dek, aad_bytes)
        return SealedSecret(
            ciphertext=ciphertext,
            nonce=nonce,
            wrapped_dek=wrap_nonce + wrapped,
            kek_version=version,
        )

    def unwrap(self, sealed: SealedSecret, *, aad: bytes) -> str:
        """Расшифровать значение после проверки AAD, версии KEK и тега.

        Raises:
            SecretVaultKeyError: KEK версии отсутствует или неверной длины.
            SecretVaultDecryptError: Конверт повреждён, AAD не совпал или ключ
                не подходит.
        """
        _validate_sealed_shape(sealed)
        aad_bytes = _require_aad(aad)
        kek = self._kek_provider.get_kek(sealed.kek_version)
        _require_key_length(kek, label=f'KEK v{sealed.kek_version}')
        dek = _unwrap_dek(sealed.wrapped_dek, kek=kek, aad=aad_bytes)
        try:
            plaintext = AESGCM(dek).decrypt(sealed.nonce, sealed.ciphertext, aad_bytes)
        except InvalidTag as exc:
            raise SecretVaultDecryptError('Шифротекст секрета не прошёл проверку подлинности.') from exc
        try:
            return plaintext.decode('utf-8')
        except UnicodeDecodeError as exc:
            raise SecretVaultDecryptError('Расшифрованное значение секрета не является UTF-8.') from exc

    def rotate_sealed(
        self,
        sealed: SealedSecret,
        *,
        aad: bytes,
        from_version: int | None = None,
        to_version: int | None = None,
    ) -> SealedSecret:
        """Перевыпустить обёртку DEK без изменения шифротекста значения.

        Raises:
            SecretVaultDecryptError: `from_version` не совпал с версией конверта
                или старая обёртка не расшифровалась.
            SecretVaultKeyError: Нужная версия KEK недоступна.
        """
        if from_version is not None and sealed.kek_version != from_version:
            raise SecretVaultDecryptError('Версия KEK конверта не совпадает с запрошенной для ротации.')
        target = self._kek_provider.active_version() if to_version is None else to_version
        if target < 1:
            raise SecretVaultKeyError('Версия KEK для ротации должна быть положительным целым.')
        old_kek = self._kek_provider.get_kek(sealed.kek_version)
        new_kek = self._kek_provider.get_kek(target)
        return rewrap_sealed(
            sealed,
            aad=aad,
            old_kek=old_kek,
            new_kek=new_kek,
            new_kek_version=target,
        )


def rewrap_wrapped_dek(wrapped_dek: bytes, *, aad: bytes, old_kek: bytes, new_kek: bytes) -> bytes:
    """Развернуть DEK старым KEK и обернуть новым с новым nonce.

    Шифротекст значения и его nonce не трогаются: AAD строки остаётся прежним.

    Raises:
        SecretVaultKeyError: Ключ не 32 байта или обёртка имеет неверную длину.
        SecretVaultDecryptError: Старый KEK/AAD не подходят к обёртке DEK.
    """
    _require_key_length(old_kek, label='старый KEK')
    _require_key_length(new_kek, label='новый KEK')
    aad_bytes = _require_aad(aad)
    if len(wrapped_dek) != WRAPPED_DEK_BYTES:
        raise SecretVaultDecryptError('Обёрнутый DEK повреждён.')
    dek = _unwrap_dek(wrapped_dek, kek=old_kek, aad=aad_bytes)
    wrap_nonce = os.urandom(NONCE_BYTES)
    wrapped = AESGCM(new_kek).encrypt(wrap_nonce, dek, aad_bytes)
    return wrap_nonce + wrapped


def rewrap_sealed(
    sealed: SealedSecret,
    *,
    aad: bytes,
    old_kek: bytes,
    new_kek: bytes,
    new_kek_version: int,
) -> SealedSecret:
    """Вернуть конверт с перевыпущенным `wrapped_dek` и новой версией KEK.

    Raises:
        SecretVaultKeyError: Некорректная длина ключа/версии.
        SecretVaultDecryptError: Обёртка DEK повреждена или не расшифровалась.
    """
    if not isinstance(new_kek_version, int) or isinstance(new_kek_version, bool) or new_kek_version < 1:
        raise SecretVaultKeyError('Версия нового KEK должна быть положительным целым.')
    wrapped_dek = rewrap_wrapped_dek(sealed.wrapped_dek, aad=aad, old_kek=old_kek, new_kek=new_kek)
    return SealedSecret(
        ciphertext=sealed.ciphertext,
        nonce=sealed.nonce,
        wrapped_dek=wrapped_dek,
        kek_version=new_kek_version,
    )


def _unwrap_dek(wrapped_dek: bytes, *, kek: bytes, aad: bytes) -> bytes:
    """Проверить и развернуть DEK; любой сбой даёт типизированную ошибку."""
    if len(wrapped_dek) != WRAPPED_DEK_BYTES:
        raise SecretVaultDecryptError('Обёрнутый DEK повреждён.')
    wrap_nonce = wrapped_dek[:NONCE_BYTES]
    wrapped = wrapped_dek[NONCE_BYTES:]
    try:
        dek = AESGCM(kek).decrypt(wrap_nonce, wrapped, aad)
    except InvalidTag as exc:
        raise SecretVaultDecryptError('Обёрнутый DEK не прошёл проверку подлинности.') from exc
    if len(dek) != DEK_BYTES:
        raise SecretVaultDecryptError('Развёрнутый DEK имеет неверную длину.')
    return dek


def _validate_sealed_shape(sealed: SealedSecret) -> None:
    """Проверить размеры полей конверта до обращения к KEK."""
    if not isinstance(sealed.kek_version, int) or isinstance(sealed.kek_version, bool) or sealed.kek_version < 1:
        raise SecretVaultKeyError('Версия KEK секрета некорректна.')
    if not isinstance(sealed.nonce, bytes) or len(sealed.nonce) != NONCE_BYTES:
        raise SecretVaultDecryptError('Nonce секрета повреждён.')
    if not isinstance(sealed.ciphertext, bytes) or len(sealed.ciphertext) < TAG_BYTES:
        raise SecretVaultDecryptError('Шифротекст секрета повреждён.')
    if not isinstance(sealed.wrapped_dek, bytes) or len(sealed.wrapped_dek) != WRAPPED_DEK_BYTES:
        raise SecretVaultDecryptError('Обёрнутый DEK повреждён.')


def _require_key_length(key: bytes, *, label: str) -> None:
    """Проверить, что ключ имеет ровно 32 байта."""
    if not isinstance(key, bytes) or len(key) != KEK_BYTES:
        raise SecretVaultKeyError(f'{label}: ожидается ключ длиной 32 байта.')


def _require_aad(aad: bytes) -> bytes:
    """Проверить тип AAD и не принимать пустой AAD как случайный."""
    if not isinstance(aad, (bytes, bytearray)):
        raise SecretVaultValidationError('AAD должен быть байтами.')
    if not aad:
        raise SecretVaultValidationError('AAD не может быть пустым.')
    return bytes(aad)
