"""Редактирование известных значений секретов в тексте и структурированных данных.

Зачем отдельный модуль:
    * внешний API или инструмент может вернуть значение ключа в теле ответа;
      такое значение обязано быть заменено до попадания в `ToolMessage`, журнал
      событий, checkpoint или превью;
    * потоковые дельты режутся по произвольной границе чанка, поэтому наивный
      `str.replace` по каждому чанку пропускает секрет, разрезанный между двумя
      чанками. `StreamingSecretRedactor` держит хвост длины `max_len - 1` и
      отдаёт только безопасный префикс.

Значения секретов не логируются и не сериализуются; классы только заменяют
совпадения на `[REDACTED_SECRET]`.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from src.domain.secrets_vault import MIN_SECRET_VALUE_CHARS

if TYPE_CHECKING:
    from collections.abc import Generator, Iterable

__all__ = [
    'REDACTED_SECRET',
    'SecretRedactionScope',
    'SecretRedactor',
    'StreamingSecretRedactor',
    'current_secret_redactor',
    'redact_current_secrets',
    'redact_current_value',
    'register_current_secret',
    'secret_redaction_scope',
]

#: Замена найденного значения секрета.
REDACTED_SECRET = '[REDACTED_SECRET]'  # noqa: S105 - маркер маски, не пароль

#: Минимальная длина значения согласована с Secret Vault: каждый допустимый
#: секрет обязан редактироваться, а короткие строки дают ложные совпадения.
_MIN_SECRET_CHARS = MIN_SECRET_VALUE_CHARS

#: Предел рекурсии при редактировании JSON-подобных структур.
_MAX_REDACTION_DEPTH = 12


class SecretRedactor:
    """Заменять известные значения секретов на `[REDACTED_SECRET]`."""

    __slots__ = ('_secrets',)

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        """Запомнить непустые значения секретов (длинные заменяются первыми)."""
        unique: set[str] = set()
        for item in secrets:
            if not isinstance(item, str):
                continue
            value = item.strip()
            if len(value) >= _MIN_SECRET_CHARS:
                unique.add(value)
        self._secrets: tuple[str, ...] = tuple(sorted(unique, key=len, reverse=True))

    def __bool__(self) -> bool:
        """Есть ли значения для редактирования."""
        return bool(self._secrets)

    @property
    def max_secret_length(self) -> int:
        """Длина самого длинного отслеживаемого значения."""
        return len(self._secrets[0]) if self._secrets else 0

    @property
    def values(self) -> tuple[str, ...]:
        """Отслеживаемые значения в порядке длины (для потокового редактора)."""
        return self._secrets

    def add(self, value: str) -> None:
        """Добавить значение, если оно ещё не отслеживается."""
        if not isinstance(value, str):
            return
        cleaned = value.strip()
        if len(cleaned) < _MIN_SECRET_CHARS or cleaned in self._secrets:
            return
        values = set(self._secrets)
        values.add(cleaned)
        self._secrets = tuple(sorted(values, key=len, reverse=True))

    def redact(self, text: str) -> str:
        """Заменить все известные значения секретов в строке."""
        if not text or not self._secrets:
            return text
        result = text
        for secret in self._secrets:
            if secret in result:
                result = result.replace(secret, REDACTED_SECRET)
        return result

    def redact_value(self, value: Any, *, _depth: int = 0) -> Any:
        """Рекурсивно заменить секреты в строках JSON-подобной структуры."""
        if not self._secrets or _depth > _MAX_REDACTION_DEPTH:
            return value
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, Mapping):
            return {
                self.redact(str(key)) if isinstance(key, str) else key: self.redact_value(item, _depth=_depth + 1)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [self.redact_value(item, _depth=_depth + 1) for item in value]
        if isinstance(value, tuple):
            return tuple(self.redact_value(item, _depth=_depth + 1) for item in value)
        return value


class StreamingSecretRedactor:
    """Чанк-безопасное редактирование потока с overlap `max_len - 1`.

    `feed` возвращает только тот префикс, который уже нельзя дополнить до
    секрета следующими чанками; `flush` обрабатывает оставшийся хвост в конце.
    """

    __slots__ = ('_buffer', '_redactor')

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        """Создать потоковый редактор с тем же набором значений."""
        self._redactor = SecretRedactor(secrets)
        self._buffer = ''

    def feed(self, chunk: str) -> str:
        """Принять чанк и вернуть безопасный для публикации префикс."""
        if not chunk:
            return ''
        if not self._redactor:
            return chunk
        self._buffer += chunk
        return self._drain(final=False)

    def flush(self) -> str:
        """Вернуть остаток буфера после финального редактирования."""
        if not self._redactor:
            rest = self._buffer
            self._buffer = ''
            return rest
        return self._drain(final=True)

    def _drain(self, *, final: bool) -> str:
        """Собрать безопасный префикс и оставить хвост для следующего чанка."""
        buffer = self._buffer
        if not buffer:
            return ''
        secrets = self._redactor._secrets
        max_len = len(secrets[0])
        limit = len(buffer) if final else max(0, len(buffer) - (max_len - 1))
        out: list[str] = []
        index = 0
        while index < limit:
            matched = _match_secret(buffer, index, secrets)
            if matched is not None:
                out.append(REDACTED_SECRET)
                index += matched
                continue
            out.append(buffer[index])
            index += 1
        self._buffer = buffer[index:]
        return ''.join(out)


def _match_secret(buffer: str, index: int, secrets: tuple[str, ...]) -> int | None:
    """Вернуть длину секрета, начинающегося в позиции, либо `None`."""
    remaining = buffer[index:]
    for secret in secrets:
        if remaining.startswith(secret):
            return len(secret)
    return None


class SecretRedactionScope:
    """Изменяемый набор секретов, известных текущему запуску для редактирования."""

    __slots__ = ('redactor',)

    def __init__(self) -> None:
        """Создать пустой набор секретов текущего запуска."""
        self.redactor = SecretRedactor()

    def register(self, value: str) -> None:
        """Запомнить значение, раскрытое на границе egress этого запуска."""
        self.redactor.add(value)

    def redact(self, text: str) -> str:
        """Заредактировать строку текущим набором."""
        return self.redactor.redact(text)


_CURRENT_REDACTION: ContextVar[SecretRedactionScope | None] = ContextVar(
    'sisyphus_secret_redaction_scope',
    default=None,
)


def current_secret_redactor() -> SecretRedactor | None:
    """Вернуть редактор текущего контекста запуска либо `None`."""
    scope = _CURRENT_REDACTION.get()
    return scope.redactor if scope is not None else None


def redact_current_secrets(text: str) -> str:
    """Заредактировать строку секретами текущего запуска (если контекст задан)."""
    redactor = current_secret_redactor()
    return redactor.redact(text) if redactor is not None else text


def redact_current_value(value: Any) -> Any:
    """Рекурсивно заредактировать строки в JSON-подобном payload текущего запуска."""
    redactor = current_secret_redactor()
    return redactor.redact_value(value) if redactor is not None else value


def register_current_secret(value: str) -> None:
    """Добавить раскрытое значение в редактор текущего запуска (если он есть)."""
    scope = _CURRENT_REDACTION.get()
    if scope is not None:
        scope.register(value)


@contextmanager
def secret_redaction_scope() -> Generator[SecretRedactionScope]:
    """Привязать свежий набор секретов на время исполнения запуска.

    Восстанавливает previous-value, а не `Token`: async-генератор исполнителя
    может продвигаться из разных задач.
    """
    previous = _CURRENT_REDACTION.get()
    scope = SecretRedactionScope()
    _CURRENT_REDACTION.set(scope)
    try:
        yield scope
    finally:
        _CURRENT_REDACTION.set(previous)
