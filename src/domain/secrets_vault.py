"""Домен Secret Vault: область секрета, непрозрачная ссылка и валидация.

Значение секрета в домен не входит: домен знает только область, ключ
привязки, идентификатор и допустимые хосты. Все проверки здесь не зависят от
хранилища и криптографии, поэтому одинаково применяются к записи, чтению и
ротации.

Инварианты:
    * `user_id`, `scope`, `binding_key` и `secret_id` не содержат `:` — AAD
      собирается через этот разделитель и не должен допускать склейку границ;
    * `allowed_hosts` — нормализованные имена хостов без схемы, порта, пути,
      userinfo и wildcard, не больше 20 значений;
    * значение секрета не короче `MIN_SECRET_VALUE_CHARS`: короткие строки
      нельзя надёжно редактировать в тексте и они дают ложные совпадения;
    * подсказка отображения (`display_hint`) не длиннее 12 символов и для
      значений короче `MIN_DISPLAY_HINT_SECRET_LEN` равна `***`, а длиннее
      показывает не больше четверти значения, чтобы не раскрывать секрет.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    'DISPLAY_HINT_MASK',
    'MAX_ALLOWED_HOSTS',
    'MAX_BINDING_KEY_CHARS',
    'MAX_HOST_CHARS',
    'MAX_SECRET_ID_CHARS',
    'MAX_SECRET_VALUE_CHARS',
    'MAX_USER_ID_CHARS',
    'MIN_DISPLAY_HINT_SECRET_LEN',
    'MIN_SECRET_VALUE_CHARS',
    'SecretRef',
    'SecretScope',
    'SecretVaultDecryptError',
    'SecretVaultError',
    'SecretVaultKeyError',
    'SecretVaultSecretNotFoundError',
    'SecretVaultSecretRevokedError',
    'SecretVaultValidationError',
    'coerce_secret_scope',
    'normalize_allowed_host',
    'normalize_allowed_hosts',
    'normalize_secret_value',
    'secret_aad',
    'secret_display_hint',
    'validate_binding_key',
    'validate_secret_id',
    'validate_user_id',
]

#: Максимальная длина идентификатора владельца (principal).
MAX_USER_ID_CHARS = 128

#: Максимальная длина непрозрачного идентификатора секрета.
MAX_SECRET_ID_CHARS = 64

#: Максимальная длина ключа привязки внутри области.
MAX_BINDING_KEY_CHARS = 64

#: Минимальная длина значения секрета: короче нельзя надёжно редактировать
#: в тексте и отличать от обычных слов при маскировании.
MIN_SECRET_VALUE_CHARS = 12

#: Максимальная длина значения секрета в символах (PEM-ключи тоже помещаются).
MAX_SECRET_VALUE_CHARS = 8192

#: Максимальное число разрешённых хостов у одного секрета.
MAX_ALLOWED_HOSTS = 20

#: Максимальная длина имени хоста по DNS.
MAX_HOST_CHARS = 253

#: Максимальная длина одной метки имени хоста.
_MAX_HOST_LABEL_CHARS = 63

#: Минимальная длина значения, для которого показывается маска префикса/суффикса.
MIN_DISPLAY_HINT_SECRET_LEN = 16

#: Маска короткого значения: не раскрывает ни одного символа.
DISPLAY_HINT_MASK = '***'

#: Префикс и суффикс маски; вместе с `...` дают 7 символов (<= 12), а на
#: минимальной длине показа раскрывают не больше четверти секрета.
_HINT_PREFIX_CHARS = 2
_HINT_SUFFIX_CHARS = 2

_USER_ID_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.@-]*$')
_SECRET_ID_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]*$')
_BINDING_KEY_PATTERN = re.compile(r'^[a-z0-9][a-z0-9_.-]*$')
_HOST_LABEL_PATTERN = re.compile(r'^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$')

#: Верхняя граница управляющих ASCII-символов (ниже пробела).
_MIN_PRINTABLE_ORD = 32


class SecretVaultError(Exception):
    """Базовая ошибка Secret Vault; сообщение никогда не содержит значение секрета."""


class SecretVaultValidationError(SecretVaultError, ValueError):
    """Некорректные идентификатор, область, ключ привязки, хосты или значение."""


class SecretVaultKeyError(SecretVaultError):
    """KEK версии отсутствует или не является 32-байтным ключом."""


class SecretVaultDecryptError(SecretVaultError):
    """Шифротекст повреждён, AAD не совпал или ключ не подходит."""


class SecretVaultSecretNotFoundError(SecretVaultError):
    """Секрет отсутствует или не принадлежит пользователю (единый отказ)."""


class SecretVaultSecretRevokedError(SecretVaultError):
    """Секрет принадлежит пользователю, но отозван и не подлежит расшифровке."""


class SecretScope(StrEnum):
    """Назначение секрета; закрытый набор, попадает в AAD и в CHECK таблицы."""

    LLM_PROVIDER = 'llm_provider'
    USER_MCP = 'user_mcp'
    WEBHOOK = 'webhook'
    INTEGRATION = 'integration'


@dataclass(frozen=True, slots=True)
class SecretRef:
    """Непрозрачная ссылка на секрет без значения.

    Attributes:
        secret_id: Идентификатор строки в Secret Vault.
        scope: Область, к которой относится секрет.
    """

    secret_id: str
    scope: SecretScope

    def __post_init__(self) -> None:
        """Нормализовать область и проверить идентификатор до создания ссылки."""
        object.__setattr__(self, 'scope', coerce_secret_scope(self.scope))
        object.__setattr__(self, 'secret_id', validate_secret_id(self.secret_id))


def coerce_secret_scope(raw: SecretScope | str) -> SecretScope:
    """Привести строку или enum к закрытому набору `SecretScope`.

    Raises:
        SecretVaultValidationError: Значение вне закрытого набора.
    """
    if isinstance(raw, SecretScope):
        return raw
    if not isinstance(raw, str):
        raise SecretVaultValidationError('Область секрета должна быть строкой.')
    value = raw.strip().lower()
    try:
        return SecretScope(value)
    except ValueError as exc:
        allowed = ', '.join(item.value for item in SecretScope)
        raise SecretVaultValidationError(f'Область секрета неизвестна; допустимо: {allowed}.') from exc


def validate_user_id(user_id: str) -> str:
    """Проверить идентификатор владельца (principal), не пуская `:` и пробелы.

    Raises:
        SecretVaultValidationError: Пустое или недопустимое значение.
    """
    value = _require_text(user_id, name='user_id', max_chars=MAX_USER_ID_CHARS)
    if not _USER_ID_PATTERN.fullmatch(value):
        raise SecretVaultValidationError('user_id содержит недопустимые символы.')
    return value


def validate_secret_id(secret_id: str) -> str:
    """Проверить непрозрачный идентификатор секрета.

    Raises:
        SecretVaultValidationError: Пустое или недопустимое значение.
    """
    value = _require_text(secret_id, name='secret_id', max_chars=MAX_SECRET_ID_CHARS)
    if not _SECRET_ID_PATTERN.fullmatch(value):
        raise SecretVaultValidationError('secret_id содержит недопустимые символы.')
    return value


def validate_binding_key(binding_key: str) -> str:
    """Нормализовать и проверить ключ привязки внутри области.

    Ключ приводится к нижнему регистру, чтобы «OpenAI» и «openai» не создавали
    два активных секрета для одного назначения.

    Raises:
        SecretVaultValidationError: Пустое или недопустимое значение.
    """
    value = _require_text(binding_key, name='binding_key', max_chars=MAX_BINDING_KEY_CHARS).lower()
    if not _BINDING_KEY_PATTERN.fullmatch(value):
        raise SecretVaultValidationError('binding_key: допустимы a-z, 0-9, «_», «.» и «-».')
    return value


def normalize_secret_value(value: str) -> str:
    """Обрезать края значения и проверить длину и отсутствие NUL.

    Внутренние пробелы и переводы строк сохраняются: многострочные ключи
    интеграций и PEM-документы допустимы.

    Raises:
        SecretVaultValidationError: Значение не строка, короче
            `MIN_SECRET_VALUE_CHARS`, длиннее `MAX_SECRET_VALUE_CHARS` или
            содержит NUL.
    """
    if not isinstance(value, str):
        raise SecretVaultValidationError('Значение секрета должно быть строкой.')
    if len(value) > MAX_SECRET_VALUE_CHARS * 2:
        raise SecretVaultValidationError('Значение секрета слишком длинное.')
    cleaned = value.strip()
    if not cleaned:
        raise SecretVaultValidationError('Значение секрета не может быть пустым.')
    if len(cleaned) < MIN_SECRET_VALUE_CHARS:
        raise SecretVaultValidationError(f'Значение секрета короче {MIN_SECRET_VALUE_CHARS} символов.')
    if len(cleaned) > MAX_SECRET_VALUE_CHARS:
        raise SecretVaultValidationError(f'Значение секрета длиннее {MAX_SECRET_VALUE_CHARS} символов.')
    if '\x00' in cleaned:
        raise SecretVaultValidationError('Значение секрета содержит недопустимый NUL.')
    return cleaned


def normalize_allowed_host(raw: str) -> str:
    """Нормализовать один разрешённый хост.

    Поддерживаются только имена хостов (включая IPv4-литералы) в нижнем
    регистре, без схемы, порта, пути, userinfo, query, fragment и wildcard.
    Завершающая точка снимается, чтобы `example.com.` и `example.com`
    сравнивались одинаково.

    Raises:
        SecretVaultValidationError: Хост пуст или не является именем хоста.
    """
    if not isinstance(raw, str):
        raise SecretVaultValidationError('Хост должен быть строкой.')
    value = raw.strip().lower()
    if not value:
        raise SecretVaultValidationError('Пустой хост недопустим.')
    if any(char in value for char in ('://', '/', '?', '#', '@', '*', ':', '[', ']', '\\')):
        raise SecretVaultValidationError('Хост не должен содержать схему, порт, путь, userinfo или wildcard.')
    if any(char.isspace() or ord(char) < _MIN_PRINTABLE_ORD for char in value):
        raise SecretVaultValidationError('Хост не должен содержать пробелы и управляющие символы.')
    value = value.removesuffix('.')
    if not value or len(value) > MAX_HOST_CHARS:
        raise SecretVaultValidationError(f'Хост пуст или длиннее {MAX_HOST_CHARS} символов.')
    labels = value.split('.')
    if any(not label or len(label) > _MAX_HOST_LABEL_CHARS for label in labels):
        raise SecretVaultValidationError('Метка хоста пуста или длиннее 63 символов.')
    if any(_HOST_LABEL_PATTERN.fullmatch(label) is None for label in labels):
        raise SecretVaultValidationError('Хост должен состоять из латинских букв, цифр и дефисов.')
    return value


def normalize_allowed_hosts(values: Iterable[str]) -> tuple[str, ...]:
    """Нормализовать список хостов без дублей и проверить предел количества.

    Raises:
        SecretVaultValidationError: Передан не список, значений больше 20 или
            хотя бы один хост невалиден.
    """
    if isinstance(values, (str, bytes)):
        raise SecretVaultValidationError('allowed_hosts должен быть последовательностью хостов, а не строкой.')
    items = tuple(values)
    if len(items) > MAX_ALLOWED_HOSTS:
        raise SecretVaultValidationError(f'allowed_hosts: не больше {MAX_ALLOWED_HOSTS} хостов.')
    normalized: list[str] = []
    for item in items:
        host = normalize_allowed_host(item)
        if host not in normalized:
            normalized.append(host)
    return tuple(normalized)


def secret_aad(user_id: str, scope: SecretScope | str, binding_key: str, secret_id: str) -> bytes:
    """Собрать канонический AAD строки Secret Vault.

    Формат фиксирован: `user_id:scope:binding_key:secret_id` в UTF-8. Каждый
    компонент проверяется, поэтому `:` не может встретиться внутри значения и
    склеить границы двух разных строк.
    """
    normalized_user = validate_user_id(user_id)
    normalized_scope = coerce_secret_scope(scope)
    normalized_binding = validate_binding_key(binding_key)
    normalized_secret = validate_secret_id(secret_id)
    return f'{normalized_user}:{normalized_scope.value}:{normalized_binding}:{normalized_secret}'.encode()


def secret_display_hint(value: str) -> str:
    """Маска для списка: не длиннее 12 символов, короткие — `***`.

    Значение короче `MIN_DISPLAY_HINT_SECRET_LEN` маскируется полностью, чтобы
    не показывать большую его долю. Длинное значение показывает первые 2 и
    последние 2 символа: это помогает узнать сохранённый ключ, не раскрывая
    его целиком.
    """
    if len(value) < MIN_DISPLAY_HINT_SECRET_LEN:
        return DISPLAY_HINT_MASK
    return f'{value[:_HINT_PREFIX_CHARS]}...{value[-_HINT_SUFFIX_CHARS:]}'


def _require_text(value: object, *, name: str, max_chars: int) -> str:
    """Проверить непустую строку до предела без лишних символов."""
    if not isinstance(value, str):
        raise SecretVaultValidationError(f'{name} должен быть строкой.')
    cleaned = value.strip()
    if not cleaned:
        raise SecretVaultValidationError(f'{name} не может быть пустым.')
    if len(cleaned) > max_chars:
        raise SecretVaultValidationError(f'{name} длиннее {max_chars} символов.')
    return cleaned
