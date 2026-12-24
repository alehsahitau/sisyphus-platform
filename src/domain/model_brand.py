"""Определение бренда модели по её идентификатору.

Бренд выводится только из имени модели, а не из провайдера: локальная модель
`deepseek-r1:8b` в Ollama и шлюзовой id `deepseek/deepseek-r1` дают один бренд.
Неизвестное имя возвращает пустую строку, чтобы UI показал честный fallback.
"""

from __future__ import annotations

import re

__all__ = ['MODEL_BRANDS', 'infer_model_brand']

#: Канонические имена брендов; первый синоним каждой группы — значение результата.
MODEL_BRANDS: tuple[str, ...] = (
    'qwen',
    'deepseek',
    'openai',
    'anthropic',
    'google',
    'mistral',
    'meta',
    'moonshot',
    'zhipu',
    'xai',
)

#: Маска алиасов: идентификатор модели, префикс которого/которого совпал с алиасом,
#: получает бренд группы. `o1`/`o3`/`o4` разбираются отдельно как o-series.
_ALIAS_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('qwen', ('qwen',)),
    ('deepseek', ('deepseek',)),
    ('openai', ('openai', 'gpt', 'chatgpt')),
    ('anthropic', ('claude', 'anthropic')),
    ('google', ('google', 'gemini')),
    ('mistral', ('mistral', 'ministral', 'codestral')),
    ('meta', ('meta', 'llama')),
    ('moonshot', ('moonshot', 'kimi')),
    ('zhipu', ('zhipu', 'glm')),
    ('xai', ('xai', 'grok')),
)

#: Минимальная длина алиаса для префиксного совпадения (`qwen3`, `glm4`).
_MIN_PREFIX_ALIAS_LEN = 3

_TOKEN_SPLIT = re.compile(r'[^a-z0-9]+')
_O_SERIES = re.compile(r'^o[1-9](?:$|[-_.]|(?:mini|preview|pro))')


def infer_model_brand(model_id: str) -> str:
    """Вернуть канонический бренд модели либо пустую строку.

    Args:
        model_id: Идентификатор модели (например, `Qwen/Qwen3-8B`,
            `deepseek-r1:8b`, `claude-sonnet-4`). Регистр и префикс провайдера
            в пути не важны.

    Returns:
        Бренд из `MODEL_BRANDS` либо `''`, если бренд не распознан.
    """
    raw = str(model_id or '').strip().lower()
    if not raw:
        return ''
    for token in _TOKEN_SPLIT.split(raw):
        if not token:
            continue
        brand = _brand_for_token(token)
        if brand:
            return brand
    return ''


def _brand_for_token(token: str) -> str:
    """Сопоставить один токен идентификатора с группой бренда."""
    if _O_SERIES.match(token):
        return 'openai'
    for brand, aliases in _ALIAS_GROUPS:
        for alias in aliases:
            if token == alias:
                return brand
            if len(alias) >= _MIN_PREFIX_ALIAS_LEN and token.startswith(alias):
                return brand
    return ''
