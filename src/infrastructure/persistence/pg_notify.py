"""Эмиссия `pg_notify` без UI-слушателя: HMAC-канал и короткий сигнал без PII.

Канал выводится из `user_id` и секрета через HMAC-SHA256, поэтому в имени
канала нет открытого идентификатора и слушатель не может подписаться на чужой
поток без секрета. Payload — только вид сигнала и идентификатор сущности
(run_id/notification_id), без текста сообщений и секретов.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from psycopg import AsyncCursor

    from src.infrastructure.config.listen_notify import ListenNotifyConfig

__all__ = [
    'MAX_SIGNAL_BYTES',
    'PgNotifyPublisher',
    'channel_for_user',
    'encode_signal',
]

#: Лимит PostgreSQL на identifier (канал LISTEN/NOTIFY).
MAX_CHANNEL_BYTES = 63
#: Сигнал — короткий указатель, а не сообщение.
MAX_SIGNAL_BYTES = 256
_CHANNEL_PREFIX = 'sisyphus_u_'
_CHANNEL_DIGEST_CHARS = 40
_SIGNAL_KIND_RE = re.compile(r'^[a-z][a-z0-9_.]{0,31}$')
_ENTITY_RE = re.compile(r'^[\x21-\x7e]{1,128}$')


def channel_for_user(user_id: str, secret: str) -> str:
    """Вывести детерминированный HMAC-канал пользователя (≤63 байт).

    Raises:
        ValueError: Пустой `user_id` или секрет.
    """
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError('user_id для канала LISTEN/NOTIFY не задан.')
    if not isinstance(secret, str) or not secret:
        raise ValueError('Секрет LISTEN/NOTIFY не задан.')
    digest = hmac.new(secret.encode('utf-8'), user_id.strip().encode('utf-8'), hashlib.sha256).hexdigest()
    channel = f'{_CHANNEL_PREFIX}{digest[:_CHANNEL_DIGEST_CHARS]}'
    if len(channel.encode('utf-8')) > MAX_CHANNEL_BYTES:  # pragma: no cover - длина фиксирована
        raise ValueError('Канал LISTEN/NOTIFY длиннее 63 байт.')
    return channel


def encode_signal(kind: str, entity_id: str | None = None, seq: int | None = None) -> str:
    """Сериализовать короткий сигнал `{"kind","entity_id","seq"}` без PII.

    Raises:
        ValueError: Неверный вид/идентификатор, отрицательный seq или >256 байт.
    """
    if not isinstance(kind, str) or not _SIGNAL_KIND_RE.fullmatch(kind):
        raise ValueError('Некорректный вид сигнала LISTEN/NOTIFY.')
    payload: dict[str, Any] = {'kind': kind}
    if entity_id is not None:
        if not isinstance(entity_id, str) or not _ENTITY_RE.fullmatch(entity_id):
            raise ValueError('Некорректный entity_id сигнала LISTEN/NOTIFY.')
        payload['entity_id'] = entity_id
    if seq is not None:
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ValueError('seq сигнала LISTEN/NOTIFY должен быть неотрицательным целым.')
        payload['seq'] = seq
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    if len(encoded.encode('utf-8')) > MAX_SIGNAL_BYTES:
        raise ValueError('Сигнал LISTEN/NOTIFY длиннее 256 байт.')
    return encoded


@dataclass(frozen=True, slots=True)
class PgNotifyPublisher:
    """Эмиттер сигналов в уже открытой транзакции (коммит доставляет, откат — нет)."""

    enabled: bool = False
    secret: str = field(default='', repr=False)

    @property
    def active(self) -> bool:
        """Можно ли реально отправлять сигналы."""
        return self.enabled and bool(self.secret)

    @classmethod
    def disabled(cls) -> PgNotifyPublisher:
        """Выключенный эмиттер по умолчанию для конструкторов адаптеров."""
        return cls(enabled=False, secret='')

    @classmethod
    def from_config(cls, config: ListenNotifyConfig) -> PgNotifyPublisher:
        """Собрать эмиттер из типизированной конфигурации."""
        if not config.enabled:
            return cls.disabled()
        secret = config.resolved_secret()
        if not secret:
            return cls.disabled()
        return cls(enabled=True, secret=secret)

    async def emit(
        self,
        cur: AsyncCursor[Any],
        *,
        user_id: str,
        kind: str,
        entity_id: str | None = None,
        seq: int | None = None,
    ) -> bool:
        """Выполнить `SELECT pg_notify` в текущем курсоре/транзакции.

        Returns:
            `True`, если сигнал отправлен; `False` для выключенного эмиттера.
        """
        if not self.active:
            return False
        channel = channel_for_user(user_id, self.secret)
        payload = encode_signal(kind, entity_id=entity_id, seq=seq)
        await cur.execute('SELECT pg_notify(%s, %s)', (channel, payload))
        return True
