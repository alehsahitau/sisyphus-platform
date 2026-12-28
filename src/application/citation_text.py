"""Bounded-санитизация excerpt/label citation для plain-text Evidence Drawer.

Вход ограничивается окном до обработки, невидимые/управляющие символы
удаляются доменным санитайзером, HTML-подобные конструкции и опасные схемы
обезвреживаются, а `scan_text` при не-ALLOW вердикте оставляет excerpt пустым.
"""

from __future__ import annotations

import logging
import re

from src.application.citation_refs import MAX_CITATION_EXCERPT_CHARS, MAX_CITATION_LABEL_CHARS
from src.domain.security import Verdict, sanitize_untrusted_text, scan_text

__all__ = [
    'MAX_CITATION_SANITIZE_INPUT_CHARS',
    'sanitize_citation_excerpt',
    'sanitize_citation_label',
]

_log = logging.getLogger(__name__)

#: Окно входа до санитизации: защищает regex/сканер от произвольно большого текста.
MAX_CITATION_SANITIZE_INPUT_CHARS = 8000

_HTML_COMMENT = re.compile(r'<!--.*?-->', re.DOTALL)
_HTML_BLOCK = re.compile(
    r'<\s*(?P<tag>script|style|iframe|object|embed|svg|math)\b[^>]{0,500}>.*?<\s*/\s*(?P=tag)\s*>',
    re.IGNORECASE | re.DOTALL,
)
_HTML_TAG = re.compile(r'<\s*/?\s*[A-Za-z][^<>]{0,500}>|<\s*[!?][^<>]{0,500}>', re.IGNORECASE)
_DANGEROUS_SCHEME = re.compile(r'(?i)\b(?:javascript|vbscript|data)\s*:')


def _neutralize_markup(text: str) -> str:
    """Удалить HTML-подобные конструкции и опасные URL-схемы из plain-текста."""
    cleaned = _HTML_COMMENT.sub(' ', text)
    cleaned = _HTML_BLOCK.sub(' ', cleaned)
    cleaned = _HTML_TAG.sub(' ', cleaned)
    return _DANGEROUS_SCHEME.sub('', cleaned)


def _sanitize(raw: object, *, limit: int, kind: str, field: str) -> tuple[str, bool]:
    """Очистить и ограничить текст citation, вернув `(текст, truncated)`."""
    if not isinstance(raw, str) or not raw:
        return '', False
    bounded = raw[:MAX_CITATION_SANITIZE_INPUT_CHARS]
    cleaned = sanitize_untrusted_text(bounded)
    cleaned = _neutralize_markup(cleaned).strip()
    if not cleaned:
        return '', False
    scan = scan_text(cleaned)
    if scan.verdict is not Verdict.ALLOW:
        _log.warning(
            'фрагмент citation отклонён сканером',
            extra={
                'event': 'citation_text_blocked',
                'kind': kind,
                'field': field,
                'rule_ids': list(scan.rule_ids),
                'score': scan.score,
                'error_type': 'InjectionBlocked',
            },
        )
        return '', False
    truncated = len(cleaned) > limit or len(raw) > MAX_CITATION_SANITIZE_INPUT_CHARS
    return cleaned[:limit], truncated


def sanitize_citation_excerpt(raw: object, *, kind: str) -> tuple[str, bool]:
    """Вернуть безопасный plain-text excerpt (≤600) и честный признак обрезки."""
    return _sanitize(raw, limit=MAX_CITATION_EXCERPT_CHARS, kind=kind, field='excerpt')


def sanitize_citation_label(raw: object, *, kind: str) -> str:
    """Вернуть безопасный plain-text label источника (≤160)."""
    text, _ = _sanitize(raw, limit=MAX_CITATION_LABEL_CHARS, kind=kind, field='label')
    return text
