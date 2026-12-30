"""Нормализация, санитизация и ограничение полезной нагрузки ответов MCP.

Вынесено из `client.py`, чтобы транспорт/worker-задачи не смешивались с
политикой усечения, санитизации недоверенных данных и захвата больших
read-only ответов для pass-by-reference.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from src.agent_core.mcp.client import MCPCallResult, MCPContentKind
from src.agent_core.mcp.result_store import DEFAULT_MAX_ARTIFACT_BYTES, truncate_utf8_bytes
from src.domain.security import contains_secret, redact_secrets, scan_and_sanitize
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from mcp import types

    from src.infrastructure.security.secret_redaction import SecretRedactor

__all__ = [
    'MAX_MCP_RESULT_CHARS',
    'MAX_MCP_STORED_RESULT_BYTES',
    'MAX_STRUCTURED_CHARS',
    'bounded_structured',
    'log_external_risk',
    'normalize_call_tool_result',
    'sanitize_external_text',
]

_log = get_logger(__name__)

#: Максимум текста ответа инструмента, чтобы не раздувать контекст модели.
MAX_MCP_RESULT_CHARS = 20_000

#: Жёсткий верхний предел захвата полного санитизированного ответа для pass-by-reference.
MAX_MCP_STORED_RESULT_BYTES = DEFAULT_MAX_ARTIFACT_BYTES

#: Бюджет structured-части: сериализация не должна обходить текстовый лимит.
MAX_STRUCTURED_CHARS = 20_000

#: Границы обхода structured-данных до сериализации.
_MAX_STRUCTURED_DEPTH = 6
_MAX_STRUCTURED_ITEMS = 200
_MAX_STRUCTURED_STRING = 4_000
_MAX_STORED_STRUCTURED_DEPTH = 12
_MAX_STORED_STRUCTURED_ITEMS = 5_000


def sanitize_external_text(
    text: str,
    *,
    risk: set[str] | None = None,
    redactor: SecretRedactor | None = None,
) -> str:
    """Очистить внешний текст от невидимого и секретов, отметить риск без payload."""
    if not text:
        return text
    result, cleaned = scan_and_sanitize(text)
    if risk is not None:
        risk.update(finding.rule_id for finding in result.findings)
    if redactor is not None and redactor:
        redacted = redactor.redact(cleaned)
        if redacted != cleaned and risk is not None:
            risk.add('secret_redacted')
        cleaned = redacted
    if contains_secret(cleaned):
        if risk is not None:
            risk.add('secret_redacted')
        cleaned = redact_secrets(cleaned)
    return cleaned


def log_external_risk(rule_ids: set[str], *, tool: str, context: str = 'mcp_result') -> None:
    """Записать WARNING о риске внешних данных без текста и аргументов."""
    if not rule_ids:
        return
    _log.warning(
        'внешние данные MCP содержали подозрительный ввод',
        extra={'tool': tool, 'context': context, 'rule_ids': sorted(rule_ids)},
    )


def _extract_text_blocks(call_result: types.CallToolResult) -> str:
    """Собрать текстовое представление всех content-блоков ответа SDK."""
    parts: list[str] = []
    for block in call_result.content:
        block_type = getattr(block, 'type', '')
        if block_type == 'text':
            parts.append(str(getattr(block, 'text', '')))
        elif block_type in {'image', 'audio'}:
            parts.append(f'[{block_type}: {getattr(block, "mime_type", "")}]')
        elif block_type == 'resource':
            resource = getattr(block, 'resource', None)
            text = getattr(resource, 'text', None)
            uri = getattr(resource, 'uri', None)
            parts.append(str(text) if text else f'[resource: {uri}]')
        else:
            parts.append(
                json.dumps(block.model_dump(mode='json'), ensure_ascii=False)
                if hasattr(block, 'model_dump')
                else str(block)
            )
    return '\n'.join(part for part in parts if part)


def normalize_call_tool_result(
    call_result: types.CallToolResult,
    *,
    tool: str,
    redactor: SecretRedactor | None = None,
    max_stored_bytes: int = MAX_MCP_STORED_RESULT_BYTES,
) -> MCPCallResult:
    """Санитизировать и ограничить `CallToolResult`, сохраняя полный read-only payload.

    Порядок безопасности при захвате:
        1. Весь `raw_text` и строковые поля `structuredContent` санитизируются и
           редактируются от секретов целиком ДО любого усечения по байтам/символам,
           чтобы ни один префикс секрета на границе лимита не попал в результат.
        2. Инлайн-текст (в т.ч. write и error) всегда ограничивается по
           `MAX_MCP_RESULT_CHARS` с явным маркером усечения и не урезается
           молча малым `max_stored_bytes`.
        3. Если присутствуют и `text`, и усечённый `structuredContent`, оба
           канала сохраняются вместе в JSON-объекте `{'text': ..., 'structured': ...}`.
    """
    raw_text = _extract_text_blocks(call_result)
    risk: set[str] = set()
    is_error = bool(call_result.is_error)

    # Сначала полностью санитизируем и редактируем секреты — только потом режем по лимитам.
    sanitized_text = sanitize_external_text(raw_text, risk=risk, redactor=redactor) if raw_text else ''

    structured = bounded_structured(call_result.structured_content, risk=risk, redactor=redactor)
    structured_truncated = bool(structured and structured.get('truncated'))

    text = sanitized_text
    if not text and structured is not None:
        text = _serialize_bounded_json(structured)
    if len(text) > MAX_MCP_RESULT_CHARS:
        text = text[:MAX_MCP_RESULT_CHARS] + '\n[truncated: MCP result too large]'

    full_text: str | None = None
    full_text_truncated = False
    content_kind: MCPContentKind = 'text'

    if not is_error:
        if call_result.structured_content is not None and structured_truncated:
            if sanitized_text:
                full_text, full_text_truncated = _serialize_combined_payload(
                    text_channel=sanitized_text,
                    text_truncated=False,
                    structured_value=call_result.structured_content,
                    max_bytes=max_stored_bytes,
                    risk=risk,
                    redactor=redactor,
                )
            else:
                full_text, full_text_truncated = _serialize_full_structured(
                    call_result.structured_content,
                    max_bytes=max_stored_bytes,
                    risk=risk,
                    redactor=redactor,
                )
            content_kind = 'json'
        elif sanitized_text:
            stored_text, _, stored_byte_truncated = truncate_utf8_bytes(sanitized_text, max_stored_bytes)
            if len(sanitized_text) > MAX_MCP_RESULT_CHARS or stored_byte_truncated:
                full_text = stored_text
                full_text_truncated = stored_byte_truncated
                content_kind = 'text'

    log_external_risk(risk, tool=tool)
    return MCPCallResult(
        text=text,
        is_error=is_error,
        structured=structured,
        full_text=full_text,
        full_text_truncated=full_text_truncated,
        content_kind=content_kind,
    )


def _serialize_bounded_json(bounded: dict[str, Any]) -> str:
    """Сериализовать уже ограниченную structured-часть для текстового fallback."""
    try:
        serialized = json.dumps(bounded, ensure_ascii=False)
    except TypeError, ValueError:
        serialized = str(bounded)
    return serialized[:MAX_MCP_RESULT_CHARS]


def _serialize_combined_payload(
    *,
    text_channel: str,
    text_truncated: bool,
    structured_value: Any,
    max_bytes: int,
    risk: set[str] | None = None,
    redactor: SecretRedactor | None = None,
) -> tuple[str, bool]:
    """Сохранить оба канала (`text` и `structured`) вместе в одном JSON до `max_bytes`."""
    text_budget = max(256, max_bytes // 2)
    bounded_text, text_bytes, text_cut = truncate_utf8_bytes(text_channel, text_budget)
    structured_budget = max(256, max_bytes - text_bytes)
    budget = [structured_budget]
    clipped, walk_truncated = _clip(
        structured_value,
        depth=0,
        budget=budget,
        risk=risk,
        redactor=redactor,
        max_depth=_MAX_STORED_STRUCTURED_DEPTH,
        max_items=_MAX_STORED_STRUCTURED_ITEMS,
        max_string=structured_budget,
    )
    combined = {'text': bounded_text, 'structured': clipped}
    try:
        serialized = json.dumps(combined, ensure_ascii=False)
    except TypeError, ValueError:
        serialized = sanitize_external_text(str(combined), risk=risk, redactor=redactor)
    bounded, _, byte_truncated = truncate_utf8_bytes(serialized, max_bytes)
    return bounded, bool(text_truncated or text_cut or walk_truncated or byte_truncated)


def _serialize_full_structured(
    value: Any,
    *,
    max_bytes: int,
    risk: set[str] | None = None,
    redactor: SecretRedactor | None = None,
) -> tuple[str, bool]:
    """Сериализовать санитизированный `structuredContent` до жёсткого лимита байт."""
    budget = [max_bytes]
    clipped, walk_truncated = _clip(
        value,
        depth=0,
        budget=budget,
        risk=risk,
        redactor=redactor,
        max_depth=_MAX_STORED_STRUCTURED_DEPTH,
        max_items=_MAX_STORED_STRUCTURED_ITEMS,
        max_string=max_bytes,
    )
    try:
        serialized = json.dumps(clipped, ensure_ascii=False)
    except TypeError, ValueError:
        serialized = sanitize_external_text(str(clipped), risk=risk, redactor=redactor)
    bounded, _, byte_truncated = truncate_utf8_bytes(serialized, max_bytes)
    return bounded, bool(walk_truncated or byte_truncated)


def bounded_structured(
    value: Any,
    *,
    risk: set[str] | None = None,
    redactor: SecretRedactor | None = None,
) -> dict[str, Any] | None:
    """Вернуть structured-часть, не превышающую бюджет по глубине и объёму.

    Обход выполняется до `json.dumps`: многомегабайтная структура не должна
    раздувать tool message и контекст модели. При усечении ставится явный флаг,
    чтобы модель не приняла preview за полные данные.
    """
    if value is None:
        return None
    budget = [MAX_STRUCTURED_CHARS]
    bounded, truncated = _clip(value, depth=0, budget=budget, risk=risk, redactor=redactor)
    result = dict(bounded) if isinstance(bounded, dict) else {'value': bounded}
    if truncated:
        result['truncated'] = True
    return result


def _clip(  # noqa: C901, PLR0911 - явные ветки JSON и настраиваемые пределы обхода
    value: Any,
    *,
    depth: int,
    budget: list[int],
    risk: set[str] | None = None,
    redactor: SecretRedactor | None = None,
    max_depth: int = _MAX_STRUCTURED_DEPTH,
    max_items: int = _MAX_STRUCTURED_ITEMS,
    max_string: int = _MAX_STRUCTURED_STRING,
) -> tuple[Any, bool]:
    """Рекурсивно урезать JSON-подобное значение по бюджету символов."""
    if budget[0] <= 0:
        return '[truncated]', True
    if depth > max_depth:
        return '[truncated: depth]', True
    if isinstance(value, str):
        text = sanitize_external_text(value, risk=risk, redactor=redactor)
        budget[0] -= len(text)
        if len(text) > max_string:
            return text[:max_string], True
        return text, False
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        truncated = False
        for index, (key, item) in enumerate(value.items()):
            if index >= max_items or budget[0] <= 0:
                truncated = True
                break
            clipped, item_truncated = _clip(
                item,
                depth=depth + 1,
                budget=budget,
                risk=risk,
                redactor=redactor,
                max_depth=max_depth,
                max_items=max_items,
                max_string=max_string,
            )
            result[sanitize_external_text(str(key), risk=risk, redactor=redactor)[:200]] = clipped
            truncated = truncated or item_truncated
        return result, truncated
    if isinstance(value, (list, tuple, set)):
        items: list[Any] = []
        truncated = False
        for index, item in enumerate(value):
            if index >= max_items or budget[0] <= 0:
                truncated = True
                break
            clipped, item_truncated = _clip(
                item,
                depth=depth + 1,
                budget=budget,
                risk=risk,
                redactor=redactor,
                max_depth=max_depth,
                max_items=max_items,
                max_string=max_string,
            )
            items.append(clipped)
            truncated = truncated or item_truncated
        return items, truncated
    if isinstance(value, (int, float, bool)) or value is None:
        budget[0] -= 16
        return value, False
    text = sanitize_external_text(str(value), risk=risk, redactor=redactor)
    budget[0] -= len(text)
    return text[:max_string], True
