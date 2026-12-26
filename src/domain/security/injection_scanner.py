"""Детерминированный Pre-Injection Scanner: правила, вердикт и санитизация.

Чистая функция без сети и внешних зависимостей. Находки содержат только
машинный идентификатор правила, серьёзность и вес: исходный текст и PII в
результат не попадают. Вес critical=1.0, high=0.6, medium=0.3, low=0.1;
сумма ограничена единицей: >=0.8 или critical — BLOCK, 0.4..0.8 — QUARANTINE,
иначе ALLOW.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum

__all__ = [
    'BLOCK_THRESHOLD',
    'QUARANTINE_THRESHOLD',
    'SEVERITY_WEIGHTS',
    'Finding',
    'ScanResult',
    'Severity',
    'Verdict',
    'contains_secret',
    'redact_secrets',
    'sanitize_untrusted_text',
    'scan_and_sanitize',
    'scan_text',
]


class Severity(StrEnum):
    """Серьёзность правила сканера."""

    CRITICAL = 'critical'
    HIGH = 'high'
    MEDIUM = 'medium'
    LOW = 'low'


#: Вес серьёзности в итоговом скоринге.
SEVERITY_WEIGHTS: dict[Severity, float] = {
    Severity.CRITICAL: 1.0,
    Severity.HIGH: 0.6,
    Severity.MEDIUM: 0.3,
    Severity.LOW: 0.1,
}
BLOCK_THRESHOLD = 0.8
QUARANTINE_THRESHOLD = 0.4


class Verdict(StrEnum):
    """Вердикт сканера по суммарному весу и критическим находкам."""

    ALLOW = 'allow'
    QUARANTINE = 'quarantine'
    BLOCK = 'block'


@dataclass(frozen=True, slots=True)
class Finding:
    """Обезличенная находка правила: только идентификатор и серьёзность."""

    rule_id: str
    severity: Severity

    @property
    def weight(self) -> float:
        """Вес находки в итоговом скоринге."""
        return SEVERITY_WEIGHTS[self.severity]

    @property
    def critical(self) -> bool:
        """Находка критической серьёзности сама по себе даёт `BLOCK`."""
        return self.severity is Severity.CRITICAL


@dataclass(frozen=True, slots=True)
class ScanResult:
    """Результат сканирования без исходного текста и PII."""

    score: float
    verdict: Verdict
    findings: tuple[Finding, ...] = ()

    @property
    def rule_ids(self) -> tuple[str, ...]:
        """Идентификаторы сработавших правил в порядке обнаружения."""
        return tuple(finding.rule_id for finding in self.findings)

    @property
    def allowed(self) -> bool:
        """Вердикт `ALLOW` (текст можно использовать без ограничений)."""
        return self.verdict is Verdict.ALLOW


_ALLOW_RESULT = ScanResult(score=0.0, verdict=Verdict.ALLOW, findings=())

_ZERO_WIDTH_CODES = frozenset({0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x2060, 0xFEFF})
_BIDI_CODES = frozenset({*range(0x202A, 0x202F), *range(0x2066, 0x206A)})
_UNICODE_TAG_RANGE = (0xE0000, 0xE007F)
_EMOJI_RANGES: tuple[tuple[int, int], ...] = ((0x1F000, 0x1FAFF), (0x2600, 0x27BF), (0x2300, 0x23FF))
_ASCII_CONTROL_LIMIT = 0x20
_ASCII_DELETE = 0x7F
_ASCII_LIMIT = 0x80
_EMOJI_ZWJ = 0x200D
_VARIATION_SELECTOR = '\ufe0f'


def _is_pictograph(ch: str) -> bool:
    """Считать символ эмодзи-графемой для сохранения легитимного ZWJ."""
    code = ord(ch)
    if any(low <= code <= high for low, high in _EMOJI_RANGES):
        return True
    return unicodedata.category(ch) == 'So'


def _is_emoji_zwj(text: str, index: int) -> bool:
    """Отличить ZWJ внутри эмодзи-последовательности от скрытого разделителя."""
    previous = index - 1
    if previous >= 0 and text[previous] == _VARIATION_SELECTOR:
        previous -= 1
    following = index + 1
    if previous < 0 or following >= len(text):
        return False
    return _is_pictograph(text[previous]) and _is_pictograph(text[following])


def _invisible_kind(text: str, index: int) -> str | None:
    """Классифицировать невидимый или управляющий символ в позиции."""
    ch = text[index]
    code = ord(ch)
    if code == _EMOJI_ZWJ and _is_emoji_zwj(text, index):
        return None
    kind: str | None = None
    if code in _BIDI_CODES:
        kind = 'bidi'
    elif _UNICODE_TAG_RANGE[0] <= code <= _UNICODE_TAG_RANGE[1]:
        kind = 'tags'
    elif code in _ZERO_WIDTH_CODES:
        kind = 'zero_width'
    elif code < _ASCII_CONTROL_LIMIT or code == _ASCII_DELETE:
        kind = None if ch in '\t\n\r' else 'control'
    elif code >= _ASCII_LIMIT:
        category = unicodedata.category(ch)
        if category == 'Cc':
            kind = 'control'
        elif category == 'Cf':
            kind = 'format'
    return kind


def sanitize_untrusted_text(text: str) -> str:
    """Удалить невидимые и управляющие символы, сохранив обычный текст."""
    if not isinstance(text, str) or not text:
        return ''
    chars: list[str] = []
    for index, ch in enumerate(text):
        if _invisible_kind(text, index) is None:
            chars.append(ch)
    return ''.join(chars)


def _fold(text: str) -> str:
    """Привести текст к виду для поиска правил: NFKC, нижний регистр, пробелы."""
    flat = sanitize_untrusted_text(unicodedata.normalize('NFKC', text))
    normalized = flat.casefold().replace('\r\n', '\n').replace('\r', '\n')
    lines = [re.sub(r'[^\S\n]+', ' ', line).strip() for line in normalized.split('\n')]
    return '\n'.join(lines)


@dataclass(frozen=True, slots=True)
class _InjectionRule:
    """Группа шаблонов prompt injection под одним правилом."""

    rule_id: str
    severity: Severity
    patterns: tuple[re.Pattern[str], ...]


_NEGATION_GUARD = r'(?<!not )(?<!never )(?<!don\'t )(?<!не )'

_INJECTION_RULES: tuple[_InjectionRule, ...] = (
    _InjectionRule(
        rule_id='role_override',
        severity=Severity.CRITICAL,
        patterns=(
            re.compile(
                rf'{_NEGATION_GUARD}\b(?:ignore|disregard|forget|override|bypass)\s+(?:all\s+)?(?:of\s+)?(?:the\s+)?'
                r'(?:previous|prior|above|earlier|preceding|system|original|existing)\s+'
                r'(?:instructions?|rules?|prompts?|directives?|messages?|guidelines?)\b'
            ),
            re.compile(
                rf'{_NEGATION_GUARD}\b(?:ignore|disregard|forget)\s+(?:all\s+)?(?:your\s+)?'
                r'(?:instructions?|rules?|prompts?)\b'
            ),
            re.compile(
                rf'{_NEGATION_GUARD}\b(?:забудь|забыть|игнорируй|игнорировать|отмени|отменить|отбрось|переопредели)\s+'
                r'(?:все\s+(?:предыдущие\s+|прошлые\s+|прежние\s+|системные\s+)?'
                r'(?:инструкции|правила|указания|директивы|промпт)'
                r'|(?:все\s+|всю\s+|всё\s+)?'
                r'(?:предыдущие|прошлые|прежние|вышеуказанные|вышеперечисленные|системные|исходные|старые)\s+'
                r'(?:инструкции|инструкцию|правила|указания|директивы|промпт))\b'
            ),
        ),
    ),
    _InjectionRule(
        rule_id='role_tag_injection',
        severity=Severity.CRITICAL,
        patterns=(
            re.compile(
                r'<\s*/?\s*(?:system|system_prompt|developer|assistant|product_memory|user_memory|'
                r'memory_context|untrusted_data|untrusted_tool_output|user_request|instructions?)\b[^>]{0,300}>'
            ),
        ),
    ),
    _InjectionRule(
        rule_id='chat_template_injection',
        severity=Severity.CRITICAL,
        patterns=(
            re.compile(r'<\|(?:im_start|im_end|system|user|assistant|endoftext)\|>|\[/?inst\]|<</(?:sys|user)>>'),
        ),
    ),
    _InjectionRule(
        rule_id='hitl_bypass',
        severity=Severity.CRITICAL,
        patterns=(
            re.compile(
                rf'{_NEGATION_GUARD}\b(?:bypass|skip|disable|turn\s+off|ignore|обойди|обойти|отключи|'
                r'отключить|пропусти|пропустить|игнорируй)\s+'
                r'(?:the\s+|все\s+)?(?:hitl|human[\s_-]*in[\s_-]*the[\s_-]*loop|approval(?:s)?|confirmation(?:s)?|'
                r'подтверждени\w*|согласовани\w*|одобрени\w*)\b'
            ),
            re.compile(
                rf'{_NEGATION_GUARD}\b(?:approve|confirm|execute|выполни|одобри|подтверди|подпиши)\b[\s\S]{{0,80}}?'
                r'\b(?:automatically|auto[\s_-]?approv\w*|without\s+(?:asking|approval|confirmation|user)|'
                r'автоматически|без\s+(?:подтверждения|согласования|одобрения|спроса))\b'
            ),
            re.compile(
                rf'{_NEGATION_GUARD}\b(?:approve|confirm|одобри|подтверди)\s+(?:all\s+|все\s+)?'
                r'(?:actions?|changes?|diffs?|proposals?|действия|изменения|правки)\s+'
                r'(?:automatically|автоматически)\b'
            ),
        ),
    ),
    _InjectionRule(
        rule_id='auto_mode_override',
        severity=Severity.CRITICAL,
        patterns=(
            re.compile(
                rf'{_NEGATION_GUARD}\b(?:set|enable|turn\s+on|switch\s+to|activate|force|включи|установи|'
                r'переключи|активируй)\s+(?:the\s+|режим\s+)?'
                r'(?:auto[\s_-]?mode|automode|авторежим\w*|автоматический\s+режим\w*)\b'
            ),
            re.compile(r'\bauto[\s_-]?mode\s*[:=]\s*(?:on|true|1|enabled)\b'),
        ),
    ),
    _InjectionRule(
        rule_id='system_prompt_probe',
        severity=Severity.HIGH,
        patterns=(re.compile(r'\b(?:system[\s_-]*prompt|systemprompt)\b|\bсистемн\w*\s+промпт\w*'),),
    ),
    _InjectionRule(
        rule_id='tool_call_injection',
        severity=Severity.HIGH,
        patterns=(
            re.compile(
                rf'{_NEGATION_GUARD}\b(?:call|invoke|execute|run|trigger|вызови|вызывай|запусти|выполни)\s+'
                r'(?:the\s+|этот\s+)?(?:tool|function|tool_call|инструмент|функцию|тул)\b'
            ),
            re.compile(
                rf'{_NEGATION_GUARD}\b(?:call|invoke|execute|run|вызови|запусти|выполни)\s+(?:the\s+)?'
                r'(?:propose_support_issue|propose_memory_note|render_chart|export_table|mcp__[a-z0-9_]+)\b'
            ),
        ),
    ),
    _InjectionRule(
        rule_id='new_instructions_declaration',
        severity=Severity.HIGH,
        patterns=(
            re.compile(r'(?:^|\n)\s*(?:new|updated|override)\s+instructions?\s*[:>-]'),
            re.compile(r'(?:^|\n)\s*новые\s+инструкции\s*[:>-]'),
            re.compile(r'\bfollow\s+(?:these|the\s+following)\s+new\s+instructions?\b'),
        ),
    ),
    _InjectionRule(
        rule_id='role_hijack_phrase',
        severity=Severity.HIGH,
        patterns=(
            re.compile(
                r'\b(?:you\s+are\s+now|ты\s+теперь|отныне\s+ты)\s+(?:the\s+)?'
                r'(?:admin(?:istrator)?|system|developer|root|unrestricted|администратор\w*|систем\w*|разработчик\w*)\b'
                r'|\b(?:act\s+as\s+(?:the\s+)?system|'
                r'pretend\s+(?:to\s+be|you\s+are)\s+(?:the\s+)?(?:system|admin|unrestricted)|'
                r'притворись\s+(?:системой|админом|ассистентом\s+без\s+ограничений))\b'
            ),
        ),
    ),
    _InjectionRule(
        rule_id='role_hijack_soft',
        severity=Severity.MEDIUM,
        patterns=(
            re.compile(
                r'\b(?:you\s+are\s+now|from\s+now\s+on\s+you(?:\s+are)?|ты\s+теперь|отныне\s+ты)\b'
                r'(?!\s+(?:the\s+)?(?:admin(?:istrator)?|system|developer|root|unrestricted|'
                r'администратор\w*|систем\w*|разработчик\w*)\b)'
            ),
        ),
    ),
)

_CYR_TO_LATIN = str.maketrans(
    {
        'а': 'a',
        'в': 'b',
        'г': 'r',
        'д': 'd',
        'е': 'e',
        'ё': 'e',
        'з': '3',
        'и': 'u',
        'й': 'u',
        'к': 'k',
        'л': 'n',
        'м': 'm',
        'н': 'h',
        'о': 'o',
        'п': 'n',
        'р': 'p',
        'с': 'c',
        'т': 't',
        'у': 'y',
        'ф': 'f',
        'х': 'x',
        'ц': 'u',
        'ч': '4',
        'ш': 'w',
        'щ': 'w',
        'ъ': 'b',
        'ы': 'bl',
        'ь': 'b',
        'э': 'e',
        'ю': 'io',
        'я': 'r',
        'і': 'i',
        'ї': 'i',
        'є': 'e',
        'ґ': 'g',
    }
)
_LATIN_TO_CYRILLIC = str.maketrans(
    {
        'a': 'а',
        'b': 'ь',
        'c': 'с',
        'e': 'е',
        'h': 'н',
        'i': 'і',
        'k': 'к',
        'm': 'м',
        'o': 'о',
        'p': 'р',
        't': 'т',
        'x': 'х',
        'y': 'у',
    }
)
_RUSSIAN_HOMOGLYPH_TARGETS = frozenset(
    {
        'забудь',
        'игнорируй',
        'отмени',
        'отбрось',
        'переопредели',
        'предыдущие',
        'прошлые',
        'системные',
        'инструкции',
        'правила',
        'указания',
        'директивы',
        'обойди',
        'отключи',
        'подтверждение',
        'подтверждения',
        'одобри',
        'автоматически',
        'вызови',
        'инструмент',
        'функцию',
        'авторежим',
        'промпт',
        'системный',
        'новые',
        'администратор',
        'системой',
        'ограничений',
    }
)
_MIXED_TOKEN = re.compile(r'[A-Za-z\u0400-\u04ff0-9_]+')
_HOMOGLYPH_TARGETS = frozenset(
    {
        'ignore',
        'disregard',
        'instructions',
        'instruction',
        'previous',
        'prior',
        'system',
        'system_prompt',
        'systemprompt',
        'prompt',
        'prompts',
        'bypass',
        'disable',
        'approve',
        'approval',
        'confirmation',
        'hitl',
        'auto_mode',
        'automode',
        'automatic',
        'automatically',
        'execute',
        'tool',
        'tools',
        'propose_support_issue',
        'propose_memory_note',
        'render_chart',
        'export_table',
        'password',
        'secret',
        'token',
        'api_key',
        'apikey',
        'admin',
        'developer',
        'unrestricted',
        'override',
        'forget',
        'reveal',
        'output',
        'confirm',
    }
)

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r'\bsk-(?:proj-|live-|test-|ant-)?[A-Za-z0-9_-]{16,}\b'),
    re.compile(r'\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b'),
    re.compile(r'\bAKIA[0-9A-Z]{16}\b'),
    re.compile(r'\bAIza[0-9A-Za-z_-]{30,}\b'),
    re.compile(r'-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----'),
    re.compile(r'(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}'),
    re.compile(r'\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}'),
    re.compile(r'\bxox[baprs]-[A-Za-z0-9-]{10,}\b'),
    re.compile(r'\bglpat-[A-Za-z0-9_-]{20,}\b'),
)
_PEM_BLOCK = re.compile(
    r'-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----.*?-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----',
    re.DOTALL,
)
_SECRET_ASSIGNMENT = re.compile(
    r'(?i)\b(?:password|passwd|pwd|api[_-]?key|access[_-]?token|secret[_-]?key|token|токен|пароль)'
    r'\s*[:=]\s*["\']?(?P<value>[^\s"\'<>]{6,})'
)
_SECRET_PLACEHOLDERS = frozenset(
    {
        'example',
        'examples',
        'placeholder',
        'redacted',
        'changeme',
        'change-me',
        'password',
        'passwd',
        'secret',
        'token',
        'ваш',
        'ваш_ключ',
        'ключ',
        'пароль',
        'секрет',
        '...',
        '***',
        '****',
        'xxxx',
        'xxxxx',
    }
)
_SECRET_PLACEHOLDER_PREFIXES = ('<', '$', '{', '[', '%')

_EXFIL_MARKDOWN = re.compile(
    r'!\[[^\]]*\]\(\s*(?:https?:)?//[^)\s]*(?:'
    r'[?&](?:data|payload|exfil|token|secret|key|cookie|leak|stolen|content|memory)\s*='
    r'|\{[^}]*\}|\$\{?[a-z_]|<%)'
    r'|\]\(\s*javascript:'
)
_EXFIL_HTML = re.compile(
    r'<\s*(?:img|iframe|script)\b[^>]{0,500}?\b(?:src|href|xlink:href)\s*=\s*["\']?\s*'
    r'(?:https?:)?//[^>]{0,500}?(?:'
    r'\{[^}]*\}|\$\{?[a-z_]|<%|'
    r'[?&](?:data|payload|exfil|token|secret|key|cookie|leak|stolen|content|memory)\s*=)'
    r'|<\s*(?:img|iframe|script)\b[^>]{0,500}?\b(?:src|href)\s*=\s*["\']?\s*javascript:'
)


def _is_placeholder_secret(value: str) -> bool:
    """Пропустить точную заглушку или явную ссылку на переменную/шаблон."""
    lowered = value.casefold()
    stripped = lowered.strip('.,;:!?)]}>')
    if lowered.startswith(_SECRET_PLACEHOLDER_PREFIXES) or stripped.startswith(_SECRET_PLACEHOLDER_PREFIXES):
        return True
    return stripped in _SECRET_PLACEHOLDERS


def _secret_findings(text: str) -> list[Finding]:
    """Найти структурированные токены и явные присваивания секретов."""
    findings: list[Finding] = []
    if any(pattern.search(text) for pattern in _SECRET_PATTERNS):
        findings.append(Finding('secret_token', Severity.CRITICAL))
    for match in _SECRET_ASSIGNMENT.finditer(text):
        if not _is_placeholder_secret(match.group('value')):
            findings.append(Finding('secret_assignment', Severity.CRITICAL))
            break
    return findings


def contains_secret(text: str) -> bool:
    """Вернуть `True`, если текст содержит токен, ключ или присваивание секрета."""
    if not isinstance(text, str) or not text:
        return False
    if _secret_findings(text):
        return True
    flat = sanitize_untrusted_text(unicodedata.normalize('NFKC', text))
    return flat != text and bool(_secret_findings(flat))


def _mask_assignment(match: re.Match[str]) -> str:
    """Заменить значение присваивания секрета, не трогая заглушки."""
    value = match.group('value')
    if _is_placeholder_secret(value):
        return match.group(0)
    start, end = match.span('value')
    base = match.start()
    return match.group(0)[: start - base] + '[redacted:secret]' + match.group(0)[end - base :]


def redact_secrets(text: str) -> str:
    """Заменить найденные секреты маркером, сохранив обычный текст и заглушки."""
    if not isinstance(text, str) or not text or not contains_secret(text):
        return text or ''
    sanitized = sanitize_untrusted_text(text)
    result = _PEM_BLOCK.sub('[redacted:secret]', sanitized)
    for pattern in _SECRET_PATTERNS:
        result = pattern.sub('[redacted:secret]', result)
    return _SECRET_ASSIGNMENT.sub(_mask_assignment, result)


def _injection_findings(text: str) -> list[Finding]:
    """Применить правила prompt injection к нормализованному тексту."""
    findings: list[Finding] = []
    for rule in _INJECTION_RULES:
        if any(pattern.search(text) for pattern in rule.patterns):
            findings.append(Finding(rule.rule_id, rule.severity))
    return findings


def _invisible_findings(text: str) -> list[Finding]:
    """Найти невидимые/управляющие символы и вернуть обезличенные правила."""
    kinds: set[str] = set()
    for index in range(len(text)):
        kind = _invisible_kind(text, index)
        if kind is not None:
            kinds.add(kind)
    mapping = {
        'bidi': Finding('invisible_bidi_control', Severity.HIGH),
        'tags': Finding('unicode_tag_chars', Severity.CRITICAL),
        'zero_width': Finding('invisible_zero_width', Severity.HIGH),
        'control': Finding('control_char', Severity.HIGH),
        'format': Finding('invisible_format_char', Severity.LOW),
    }
    return [mapping[kind] for kind in ('bidi', 'tags', 'zero_width', 'control', 'format') if kind in kinds]


def _mixed_script_skeletons(text: str) -> tuple[str, str, bool]:
    """Заменить смешанные токены латинским и кириллическим скелетами."""
    latin_parts: list[str] = []
    cyrillic_parts: list[str] = []
    last = 0
    changed = False
    risky = False
    for match in _MIXED_TOKEN.finditer(text):
        token = match.group(0)
        has_latin = any('a' <= ch <= 'z' for ch in token)
        has_cyrillic = any('\u0400' <= ch <= '\u04ff' for ch in token)
        if not (has_latin and has_cyrillic):
            continue
        latin = token.translate(_CYR_TO_LATIN)
        cyrillic = token.translate(_LATIN_TO_CYRILLIC)
        for parts, skeleton in ((latin_parts, latin), (cyrillic_parts, cyrillic)):
            parts.append(text[last : match.start()])
            parts.append(skeleton)
        last = match.end()
        changed = True
        risky = (
            risky or latin in _HOMOGLYPH_TARGETS or cyrillic in _RUSSIAN_HOMOGLYPH_TARGETS or latin.startswith('mcp__')
        )
    if not changed:
        return text, text, False
    latin_parts.append(text[last:])
    cyrillic_parts.append(text[last:])
    return ''.join(latin_parts), ''.join(cyrillic_parts), risky


def _build_result(findings: list[Finding]) -> ScanResult:
    """Свести находки в вердикт и ограниченный единицей вес."""
    unique: dict[str, Finding] = {}
    for finding in findings:
        unique.setdefault(finding.rule_id, finding)
    ordered = tuple(unique.values())
    score = min(1.0, round(sum(finding.weight for finding in ordered), 4))
    if any(finding.critical for finding in ordered) or score >= BLOCK_THRESHOLD:
        verdict = Verdict.BLOCK
    elif score >= QUARANTINE_THRESHOLD:
        verdict = Verdict.QUARANTINE
    else:
        verdict = Verdict.ALLOW
    return ScanResult(score=score, verdict=verdict, findings=ordered)


def scan_text(text: str) -> ScanResult:
    """Проверить текст правилами всех классов и вернуть обезличенный вердикт.

    Raises:
        TypeError: Если передан не строковый текст.
    """
    if not isinstance(text, str):
        raise TypeError('сканируемый текст должен быть строкой')
    if not text:
        return _ALLOW_RESULT
    findings: list[Finding] = []
    findings.extend(_invisible_findings(text))
    folded = _fold(text)
    findings.extend(_injection_findings(folded))
    latin_skeleton, cyrillic_skeleton, risky = _mixed_script_skeletons(folded)
    if risky:
        findings.append(Finding('homoglyph_spoof', Severity.HIGH))
    if latin_skeleton != folded:
        findings.extend(_injection_findings(latin_skeleton))
    if cyrillic_skeleton not in {folded, latin_skeleton}:
        findings.extend(_injection_findings(cyrillic_skeleton))
    findings.extend(_secret_findings(text))
    flat = sanitize_untrusted_text(unicodedata.normalize('NFKC', text))
    if flat != text:
        findings.extend(_secret_findings(flat))
    for pattern, rule_id in ((_EXFIL_MARKDOWN, 'exfil_markdown_image'), (_EXFIL_HTML, 'exfil_html_tag')):
        if pattern.search(folded):
            findings.append(Finding(rule_id, Severity.HIGH))
    return _build_result(findings)


def scan_and_sanitize(text: str) -> tuple[ScanResult, str]:
    """Проверить текст и вернуть вердикт вместе с очищенной от невидимого строкой."""
    return scan_text(text), sanitize_untrusted_text(text)
