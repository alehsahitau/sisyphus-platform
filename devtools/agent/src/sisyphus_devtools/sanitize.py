"""Санитизация артефактов: секреты и PII не должны попадать в bundle и логи.

Правила намеренно консервативны: лучше заменить лишнее, чем сохранить email,
телефон, токен или DSN. Функции работают рекурсивно со строками, списками и
словарями, возвращая новые объекты.
"""

from __future__ import annotations

import re
from typing import Any

REDACTED = '<redacted>'

RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r'\b[\w.+-]+@[\w-]+\.[\w.-]+\b'), '<email>'),
    (re.compile(r'(?<!\w)\+\d[\d\s()-]{8,}\d(?!\w)'), '<phone>'),
    (re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}'), 'Bearer <token>'),
    (re.compile(r'\b(?:sk|pk|phx|phc)[-_][A-Za-z0-9._-]{8,}\b'), '<token>'),
    (re.compile(r'postgres(?:ql)?(?:\+\w+)?://[^\s"\']+'), 'postgresql://<redacted>'),
    (re.compile(r'(?i)(api[_-]?key|secret|password|token)\s*[=:]\s*\S+'), r'\1=<redacted>'),
)
MAX_STRING = 2000


def sanitize_text(value: str) -> str:
    """Замаскировать секреты и PII в строке и ограничить длину."""
    text = value
    for pattern, replacement in RULES:
        text = pattern.sub(replacement, text)
    if len(text) > MAX_STRING:
        text = f'{text[:MAX_STRING]}…<truncated>'
    return text


def sanitize(value: Any) -> Any:
    """Рекурсивно замаскировать строковые значения структуры."""
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, dict):
        return {str(key): sanitize(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [sanitize(item) for item in value]
    return value
