"""Наборы правил маскирования.

Правила остаются в коде, а не в toml, по двум причинам: у части из них есть
`validator` — python-функция (алгоритм Луна), и порядок альтернации задаёт
приоритет совпадений — это логика, а не настройка. Составом набора управляет
`MaskingConfig` через `strict` и `disabled_tags` (env `MASK_*`; файла
`config/masking.toml` нет — значения по умолчанию задаёт класс).
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from collections.abc import Callable


def luhn_valid(digits: str) -> bool:
    """Проверить последовательность цифр по алгоритму Луна.

    Границы длины берутся из `MaskingConfig`; импорт ленивый, иначе
    получим цикл `rules -> settings -> rules`.

    Args:
        digits: Строка, из которой берутся только цифры.

    Returns:
        `True`, если длина в допустимом диапазоне и контрольная сумма верна.
    """
    from src.infrastructure.masking.settings import MaskingConfig  # noqa: PLC0415 - разрыв цикла импорта

    config = MaskingConfig.load()
    numbers = [int(char) for char in digits if char.isdigit()]
    if not config.card_min_digits <= len(numbers) <= config.card_max_digits:
        return False

    checksum = 0
    for index, digit in enumerate(reversed(numbers)):
        value = digit
        if index % 2 == 1:
            value *= 2
            if value > config.luhn_double_limit:
                value -= config.luhn_double_limit
        checksum += value
    return checksum % 10 == 0


@dataclass(frozen=True, slots=True)
class MaskRule:
    """Правило маскирования.

    Attributes:
        tag: Имя заглушки без угловых скобок; пустая строка означает
            «совпадение оставить как есть» (используется для защиты заглушек).
        pattern: Регулярное выражение без внешних захватывающих групп;
            внутри допустимы только `(?:...)` и inline-флаги `(?i:...)`.
        validator: Необязательная проверка совпадения; при `False` текст не заменяется.
    """

    tag: str
    pattern: str
    validator: Callable[[str], bool] | None = None


#: Защита уже подставленных заглушек от повторной обработки.
PLACEHOLDER_RULE: Final[MaskRule] = MaskRule(tag='', pattern=r'<[A-Z_]{2,}>')

#: Секреты: ключи провайдеров, токены, приватные ключи.
SECRET_RULES: Final[tuple[MaskRule, ...]] = (
    MaskRule('PRIVATE_KEY', r'-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----[\s\S]*?-----END (?:[A-Z ]+ )?PRIVATE KEY-----'),
    MaskRule('JWT', r'\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}'),
    MaskRule('BEARER_TOKEN', r'(?i:bearer|basic)\s+[A-Za-z0-9._~+/=-]{12,}'),
    MaskRule('AWS_ACCESS_KEY', r'\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b'),
    MaskRule('GOOGLE_API_KEY', r'\bAIza[0-9A-Za-z_-]{35}\b'),
    MaskRule('GITHUB_TOKEN', r'\bgh[pousr]_[A-Za-z0-9]{30,}\b'),
    MaskRule('SLACK_TOKEN', r'\bxox[abprs]-[A-Za-z0-9-]{10,}\b'),
    MaskRule('STRIPE_KEY', r'\b[sprk]k?_(?:live|test)_[A-Za-z0-9]{16,}\b'),
    MaskRule('TELEGRAM_TOKEN', r'\b\d{8,10}:[A-Za-z0-9_-]{30,}\b'),
    MaskRule('HUGGINGFACE_TOKEN', r'\bhf_[A-Za-z0-9]{20,}\b'),
    MaskRule('LANGFUSE_KEY', r'\b(?:pk|sk)-lf-[0-9a-fA-F-]{8,}\b'),
    MaskRule('API_KEY', r'\bsk-(?:ant-|proj-|svcacct-|admin-)?[A-Za-z0-9_-]{16,}\b'),
    MaskRule('CREDENTIALS', r'(?<=://)[^\s:/@]{1,64}:[^\s/@]{1,64}(?=@)'),
)

#: Персональные данные.
PII_RULES: Final[tuple[MaskRule, ...]] = (
    MaskRule(
        'EMAIL',
        r'\b[A-Za-z0-9](?:[A-Za-z0-9._%+-]*[A-Za-z0-9])?@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,24}\b',
    ),
    # ACCOUNT стоит раньше CARD: шаблон CARD жадно захватывает 20 цифр, а
    # валидатор Луна отвергает длину > card_max_digits, не возвращая альтернации.
    MaskRule('ACCOUNT', r'\b\d{20}\b'),
    MaskRule('CARD', r'\b\d{4}(?:[ -]?\d{4}){2,4}\b', validator=luhn_valid),
    MaskRule('CARD', r'\b\d{13,19}\b', validator=luhn_valid),
    MaskRule('IBAN', r'\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){2,7}(?:[ ]?[A-Z0-9]{1,3})?\b'),
    MaskRule('SNILS', r'\b\d{3}-\d{3}-\d{3}[ ]?\d{2}\b'),
    MaskRule('PASSPORT', r'\b\d{2}\s\d{2}\s\d{6}\b'),
    MaskRule('PASSPORT', r'\b[A-Z]{2}\d{7}\b'),
    MaskRule('PASSPORT', r'\b[A-Z]\d{9}\b'),
    MaskRule('PASSPORT', r'\b[А-ЯA-Z]{2}\s\d{6}\b'),
    MaskRule('DATE', r'\b\d{4}-\d{1,2}-\d{1,2}\b'),
    MaskRule('DATE', r'\b\d{1,2}\.\d{1,2}\.\d{4}\b'),
    MaskRule('PHONE', r'\+\d{1,3}[\s.-]?\(?\d{2,4}\)?[\s.-]?\d{2,4}[\s.-]?\d{2,4}(?:[\s.-]?\d{2,4})?\b'),
    MaskRule('PHONE', r'\b8[\s.-]?\(?\d{3,4}\)?[\s.-]?\d{2,3}[\s.-]?\d{2}[\s.-]?\d{2}\b'),
    MaskRule('PHONE', r'\b[78]\d{10}\b'),
)

#: Дополнительные правила, включаются через `strict = true`: шумят в отладке,
#: но нужны для строгих контуров.
STRICT_RULES: Final[tuple[MaskRule, ...]] = (
    MaskRule('IP', r'\b(?:\d{1,3}\.){3}\d{1,3}\b'),
    MaskRule('MAC', r'\b(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}\b'),
    MaskRule('HEX_SECRET', r'\b[0-9a-fA-F]{40,}\b'),
    MaskRule('LONG_DIGITS', r'\b\d{9,}\b'),
)
