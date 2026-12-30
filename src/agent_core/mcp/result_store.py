"""Эфемерное process-local хранилище больших read-only результатов внешних MCP.

Назначение: вместо необратимого усечения больших read-only ответов внешнего MCP
хранить ограниченный санитизированный и отредактированный от секретов payload в
памяти текущего процесса и выдавать модели компактное превью + непрозрачную
ссылку `artifact_ref` (`mcpr_*`) для чтения фрагментов через
`read_mcp_result_slice`.

Границы и ограничения:
    * Явно **эфемерное process-local** хранилище без миграции БД: рестарт
      процесса, перенос HITL resume на другой worker, истечение TTL или
      вытеснение по лимиту байт/записей приводят к детерминированному
      `unavailable` без потери изоляции.
    * Строгая область `(run_id, owner_id)`: чтение сверяет оба поля в
      постоянном времени (`hmac.compare_digest`); чужая, протухшая и
      вытесненная ссылка дают одинаковый `None` без раскрытия существования.
    * Жёсткие пределы по байтам на запись, общим байтам, числу записей и TTL
      по монотонным часам; `payload` скрыт из `repr` и никогда не логируется.
    * Defense-in-depth санитизация невидимых символов и маскирование секретов
      перед сохранением (поверх санитизации клиента и `SecretRedactor`).
"""

from __future__ import annotations

import hmac
import re
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from src.agent_core.mcp.settings import MCPConfig
from src.infrastructure.logging import get_logger
from src.infrastructure.masking.masker import Masker
from src.infrastructure.masking.rules import PLACEHOLDER_RULE, SECRET_RULES
from src.infrastructure.masking.settings import MaskingConfig

if TYPE_CHECKING:
    from src.agent_core.mcp.client import MCPContentKind

__all__ = [
    'DEFAULT_INLINE_MAX_CHARS',
    'DEFAULT_MAX_ARTIFACT_BYTES',
    'DEFAULT_MAX_ENTRIES',
    'DEFAULT_MAX_SLICE_CHARS',
    'DEFAULT_MAX_TOTAL_BYTES',
    'DEFAULT_PREVIEW_CHARS',
    'DEFAULT_SLICE_LIMIT_CHARS',
    'DEFAULT_TTL_SEC',
    'MAX_SLICE_LIMIT_CHARS',
    'MCP_ARTIFACT_REF_PREFIX',
    'MCP_RESULT_CAPPED_WARNING',
    'MCP_RESULT_SLICE_METADATA_KEY',
    'MCP_RESULT_SLICE_TOOL_NAME',
    'MCPResultSlice',
    'MCPResultStore',
    'ReadMCPResultSliceArgs',
    'StoredMCPResult',
    'configure_mcp_result_store',
    'get_mcp_result_store',
    'is_mcp_result_slice_tool',
    'is_valid_mcp_artifact_ref',
    'mcp_result_slice_tool_metadata',
    'reset_mcp_result_store',
    'truncate_utf8_bytes',
]

_log = get_logger(__name__)

#: Имя зарегистрированного read-only инструмента чтения фрагментов результата MCP.
MCP_RESULT_SLICE_TOOL_NAME = 'read_mcp_result_slice'

#: Ключ metadata для дедупликации `read_mcp_result_slice` без скрытия в `tool_search`.
MCP_RESULT_SLICE_METADATA_KEY = 'mcp_result_reader'

#: Префикс непрозрачной ссылки на сохранённый результат MCP.
MCP_ARTIFACT_REF_PREFIX = 'mcpr_'

#: Стабильный код предупреждения при усечении результата на жёстком пределе байт.
MCP_RESULT_CAPPED_WARNING = 'mcp_result_capped_at_max_bytes'

#: Дефолтные границы хранилища (совпадают с `MCPConfig`).
DEFAULT_INLINE_MAX_CHARS = 4_000
DEFAULT_PREVIEW_CHARS = 1_500
DEFAULT_MAX_ARTIFACT_BYTES = 262_144
DEFAULT_MAX_TOTAL_BYTES = 4_194_304
DEFAULT_MAX_ENTRIES = 64
DEFAULT_TTL_SEC = 900.0
DEFAULT_SLICE_LIMIT_CHARS = 4_000
DEFAULT_MAX_SLICE_CHARS = 8_000
MAX_SLICE_LIMIT_CHARS = 16_000

_ARTIFACT_REF_RE = re.compile(r'^mcpr_[A-Za-z0-9_-]{16,64}$')
_INVISIBLE_CHARS_RE = re.compile(r'[\u200b-\u200f\u202a-\u202e\u2060-\u206f\ufeff]')
_UTF8_CONT_MASK = 0xC0
_UTF8_CONT_PREFIX = 0x80

#: Defense-in-depth маскировщик только токенов/ключей (`SECRET_RULES`) без
#: `key_aware`/контекстных PII-правил, чтобы не портить JSON и идентификаторы.
_SECRET_MASKER = Masker(
    MaskingConfig(key_aware=False),
    rules=(PLACEHOLDER_RULE, *SECRET_RULES),
)


class ReadMCPResultSliceArgs(BaseModel):
    """Аргументы read-only инструмента `read_mcp_result_slice`."""

    artifact_ref: str = Field(
        min_length=1,
        max_length=128,
        description='Непрозрачная ссылка artifact_ref из большого read-only результата внешнего MCP.',
    )
    offset: int = Field(
        default=0,
        ge=0,
        description='Начальное смещение в символах (от 0).',
    )
    limit: int = Field(
        default=DEFAULT_SLICE_LIMIT_CHARS,
        ge=1,
        le=MAX_SLICE_LIMIT_CHARS,
        description='Максимум символов в возвращаемом фрагменте.',
    )


def mcp_result_slice_tool_metadata() -> dict[str, Any]:
    """Маркер инструмента чтения фрагментов для идемпотентной перерегистрации."""
    return {MCP_RESULT_SLICE_METADATA_KEY: True}


def is_mcp_result_slice_tool(tool: Any) -> bool:
    """Определить инструмент `read_mcp_result_slice` по provenance-маркеру или имени."""
    metadata = getattr(tool, 'metadata', None)
    if isinstance(metadata, Mapping) and metadata.get(MCP_RESULT_SLICE_METADATA_KEY) is True:
        return True
    return str(getattr(tool, 'name', '')) == MCP_RESULT_SLICE_TOOL_NAME


def is_valid_mcp_artifact_ref(value: str) -> bool:
    """Проверить синтаксис непрозрачной ссылки `mcpr_*` до обращения в хранилище."""
    return bool(_ARTIFACT_REF_RE.fullmatch(value))


def truncate_utf8_bytes(text: str, max_bytes: int) -> tuple[str, int, bool]:
    """Усечь строку до `max_bytes` байт UTF-8 строго по границе кодовой точки.

    Args:
        text: Исходная строка.
        max_bytes: Жёсткий верхний предел в байтах UTF-8 (`>= 1`).

    Returns:
        Кортеж `(усечённый_текст, размер_в_байтах, было_ли_усечение)`.
    """
    raw = text.encode('utf-8')
    if len(raw) <= max_bytes:
        return text, len(raw), False
    end = max(0, max_bytes)
    while end > 0 and (raw[end] & _UTF8_CONT_MASK) == _UTF8_CONT_PREFIX:
        end -= 1
    return raw[:end].decode('utf-8'), end, True


def _scrub_before_store(text: str) -> str:
    """Дополнительная защита перед записью: убрать невидимое и замаскировать секреты."""
    cleaned = _INVISIBLE_CHARS_RE.sub('', text)
    return _SECRET_MASKER.mask(cleaned)


@dataclass(slots=True)
class _ResultEntry:
    """Внутренняя запись хранилища; `payload` скрыт из `repr`."""

    artifact_ref: str
    run_id: str
    owner_id: str
    server: str
    tool: str
    content_kind: MCPContentKind
    payload: str = field(repr=False)
    total_chars: int
    total_bytes: int
    source_truncated: bool
    expires_at: float


@dataclass(frozen=True, slots=True)
class StoredMCPResult:
    """Метаданные и компактное превью сохранённого большого read-only ответа MCP."""

    artifact_ref: str
    preview_text: str = field(repr=False)
    preview_chars: int
    total_chars: int
    total_bytes: int
    has_more: bool
    next_offset: int | None
    max_slice_chars: int
    source_truncated: bool
    content_kind: MCPContentKind
    ttl_sec: float


@dataclass(frozen=True, slots=True)
class MCPResultSlice:
    """Прочитанный фрагмент сохранённого результата MCP с границами пагинации."""

    artifact_ref: str
    server: str
    tool: str
    content_kind: MCPContentKind
    text: str = field(repr=False)
    offset: int
    limit: int
    returned_chars: int
    total_chars: int
    total_bytes: int
    has_more: bool
    next_offset: int | None
    source_truncated: bool


class MCPResultStore:
    """Ограниченное потокобезопасное process-local хранилище результатов MCP.

    Все лимиты применяются детерминированно под `threading.Lock`: протухшие по
    TTL записи удаляются на каждом обращении, при нехватке байт или слотов
    вытесняются самые давние (LRU) записи.
    """

    def __init__(
        self,
        *,
        inline_max_chars: int = DEFAULT_INLINE_MAX_CHARS,
        preview_chars: int = DEFAULT_PREVIEW_CHARS,
        max_artifact_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        ttl_sec: float = DEFAULT_TTL_SEC,
        max_slice_chars: int = DEFAULT_MAX_SLICE_CHARS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Создать хранилище с явными жёсткими лимитами."""
        if inline_max_chars < 1 or preview_chars < 1:
            raise ValueError('inline_max_chars и preview_chars должны быть положительными')
        if preview_chars > inline_max_chars:
            raise ValueError('preview_chars не может превышать inline_max_chars')
        if max_artifact_bytes < 1 or max_total_bytes < 1:
            raise ValueError('байтовые лимиты должны быть положительными')
        if max_artifact_bytes > max_total_bytes:
            raise ValueError('max_artifact_bytes не может превышать max_total_bytes')
        if max_entries < 1 or max_slice_chars < 1 or ttl_sec <= 0:
            raise ValueError('max_entries, max_slice_chars и ttl_sec должны быть положительными')
        self.inline_max_chars = inline_max_chars
        self.preview_chars = preview_chars
        self.max_artifact_bytes = max_artifact_bytes
        self.max_total_bytes = max_total_bytes
        self.max_entries = max_entries
        self.ttl_sec = ttl_sec
        self.max_slice_chars = max_slice_chars
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, _ResultEntry] = OrderedDict()
        self._total_bytes = 0

    @classmethod
    def from_config(
        cls,
        config: MCPConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> MCPResultStore:
        """Построить хранилище по лимитам `MCPConfig`."""
        return cls(
            inline_max_chars=config.result_inline_max_chars,
            preview_chars=config.result_preview_chars,
            max_artifact_bytes=config.result_max_artifact_bytes,
            max_total_bytes=config.result_max_total_bytes,
            max_entries=config.result_max_entries,
            ttl_sec=config.result_ttl_sec,
            max_slice_chars=config.result_slice_max_chars,
            clock=clock,
        )

    @property
    def total_bytes(self) -> int:
        """Текущий суммарный объём сохранённых записей в байтах UTF-8."""
        with self._lock:
            self._purge_expired_locked(self._clock())
            return self._total_bytes

    @property
    def entry_count(self) -> int:
        """Текущее число живых записей в хранилище."""
        with self._lock:
            self._purge_expired_locked(self._clock())
            return len(self._entries)

    def put(
        self,
        *,
        run_id: str,
        owner_id: str,
        server: str,
        tool: str,
        payload: str,
        content_kind: MCPContentKind = 'text',
        source_truncated: bool = False,
    ) -> StoredMCPResult | None:
        """Сохранить санитизированный read-only результат в области `(run_id, owner_id)`.

        Args:
            run_id: Активный идентификатор запуска (непустой).
            owner_id: Проверенный идентификатор владельца (непустой).
            server: Имя внешнего MCP-сервера.
            tool: Имя инструмента на сервере.
            payload: Уже санитизированный и отредактированный текст ответа.
            content_kind: Формат полезного содержимого (`text` или `json`).
            source_truncated: Был ли ответ урезан ещё на этапе захвата клиентом.

        Returns:
            `StoredMCPResult` с непрозрачной ссылкой и превью либо `None`, если
            область невалидна или запись не помещается в общий лимит хранилища.
        """
        if not run_id.strip() or not owner_id.strip():
            return None
        scrubbed = _scrub_before_store(payload)
        bounded_payload, payload_bytes, store_truncated = truncate_utf8_bytes(scrubbed, self.max_artifact_bytes)
        effective_truncated = bool(source_truncated or store_truncated)
        if payload_bytes > self.max_total_bytes:
            return None

        now = self._clock()
        artifact_ref = f'{MCP_ARTIFACT_REF_PREFIX}{secrets.token_urlsafe(18)}'
        entry = _ResultEntry(
            artifact_ref=artifact_ref,
            run_id=run_id,
            owner_id=owner_id,
            server=server,
            tool=tool,
            content_kind=content_kind,
            payload=bounded_payload,
            total_chars=len(bounded_payload),
            total_bytes=payload_bytes,
            source_truncated=effective_truncated,
            expires_at=now + self.ttl_sec,
        )

        evicted = 0
        with self._lock:
            self._purge_expired_locked(now)
            while self._entries and (
                self._total_bytes + payload_bytes > self.max_total_bytes or len(self._entries) >= self.max_entries
            ):
                _, oldest = self._entries.popitem(last=False)
                self._total_bytes = max(0, self._total_bytes - oldest.total_bytes)
                evicted += 1
            self._entries[artifact_ref] = entry
            self._total_bytes += payload_bytes

        if evicted:
            _log.debug(
                'вытеснены старые записи хранилища результатов MCP',
                extra={'evicted_count': evicted, 'server': server, 'tool': tool},
            )

        preview_text = bounded_payload[: self.preview_chars]
        preview_chars = len(preview_text)
        has_more = preview_chars < entry.total_chars
        return StoredMCPResult(
            artifact_ref=artifact_ref,
            preview_text=preview_text,
            preview_chars=preview_chars,
            total_chars=entry.total_chars,
            total_bytes=entry.total_bytes,
            has_more=has_more,
            next_offset=preview_chars if has_more else None,
            max_slice_chars=self.max_slice_chars,
            source_truncated=effective_truncated,
            content_kind=content_kind,
            ttl_sec=self.ttl_sec,
        )

    def read_slice(
        self,
        *,
        artifact_ref: str,
        run_id: str,
        owner_id: str,
        offset: int = 0,
        limit: int = DEFAULT_SLICE_LIMIT_CHARS,
    ) -> MCPResultSlice | None:
        """Прочитать ограниченный фрагмент сохранённого результата.

        Возвращает `None` одинаково для несуществующей, протухшей по TTL,
        вытесненной и чужой по `(run_id, owner_id)` ссылки, не раскрывая
        наличие записи у другого владельца или запуска.
        """
        if not is_valid_mcp_artifact_ref(artifact_ref) or not run_id or not owner_id:
            return None
        if offset < 0 or limit < 1:
            return None
        effective_limit = min(limit, self.max_slice_chars)
        now = self._clock()
        with self._lock:
            self._purge_expired_locked(now)
            entry = self._entries.get(artifact_ref)
            if entry is None:
                return None
            same_run = hmac.compare_digest(entry.run_id, run_id)
            same_owner = hmac.compare_digest(entry.owner_id, owner_id)
            if not (same_run and same_owner):
                return None
            # LRU-обновление порядка без продления TTL: TTL остаётся жёстким потолком.
            self._entries.move_to_end(artifact_ref)
            chunk = entry.payload[offset : offset + effective_limit]
            end_offset = offset + len(chunk)
            has_more = end_offset < entry.total_chars
            return MCPResultSlice(
                artifact_ref=artifact_ref,
                server=entry.server,
                tool=entry.tool,
                content_kind=entry.content_kind,
                text=chunk,
                offset=offset,
                limit=effective_limit,
                returned_chars=len(chunk),
                total_chars=entry.total_chars,
                total_bytes=entry.total_bytes,
                has_more=has_more,
                next_offset=end_offset if has_more else None,
                source_truncated=entry.source_truncated,
            )

    def evict_run(self, run_id: str) -> int:
        """Удалить все записи указанного запуска; вернуть число удалённых."""
        removed = 0
        with self._lock:
            for key in [key for key, item in self._entries.items() if item.run_id == run_id]:
                entry = self._entries.pop(key)
                self._total_bytes = max(0, self._total_bytes - entry.total_bytes)
                removed += 1
        return removed

    def clear(self) -> None:
        """Очистить все записи эфемерного хранилища."""
        with self._lock:
            self._entries.clear()
            self._total_bytes = 0

    def _purge_expired_locked(self, now: float) -> int:
        """Удалить все записи с истёкшим TTL (вызывать под `self._lock`)."""
        expired = [key for key, entry in self._entries.items() if entry.expires_at <= now]
        for key in expired:
            entry = self._entries.pop(key)
            self._total_bytes = max(0, self._total_bytes - entry.total_bytes)
        return len(expired)


_STORE_LOCK = threading.Lock()
_DEFAULT_STORE_BOX: list[MCPResultStore | None] = [None]


def get_mcp_result_store() -> MCPResultStore:
    """Вернуть единое эфемерное process-local хранилище результатов MCP."""
    with _STORE_LOCK:
        current = _DEFAULT_STORE_BOX[0]
        if current is None:
            current = MCPResultStore.from_config(MCPConfig())
            _DEFAULT_STORE_BOX[0] = current
        return current


def configure_mcp_result_store(config: MCPConfig) -> MCPResultStore:
    """Создать или вернуть process-local хранилище, согласованное с `MCPConfig`.

    Если хранилище ещё не создано или лимиты конфига изменились, создаётся
    новый ограниченный экземпляр с актуальными лимитами.
    """
    with _STORE_LOCK:
        current = _DEFAULT_STORE_BOX[0]
        if current is None or (
            current.inline_max_chars != config.result_inline_max_chars
            or current.preview_chars != config.result_preview_chars
            or current.max_artifact_bytes != config.result_max_artifact_bytes
            or current.max_total_bytes != config.result_max_total_bytes
            or current.max_entries != config.result_max_entries
            or current.ttl_sec != config.result_ttl_sec
            or current.max_slice_chars != config.result_slice_max_chars
        ):
            current = MCPResultStore.from_config(config)
            _DEFAULT_STORE_BOX[0] = current
        return current


def reset_mcp_result_store() -> None:
    """Сбросить process-local хранилище (для изоляции тестов)."""
    with _STORE_LOCK:
        current = _DEFAULT_STORE_BOX[0]
        if current is not None:
            current.clear()
        _DEFAULT_STORE_BOX[0] = None
