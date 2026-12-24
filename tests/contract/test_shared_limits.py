"""Единый источник повторяемых пределов и параметров.

Тест не проверяет значения (их держат свои модули), а запрещает вторую копию
объявления: расхождение копий уже приводило к разным пределам у двух
провайдеров поиска и у схемы инструмента с серверным гейтвеем.
"""

from __future__ import annotations

import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SRC = _ROOT / 'src'

#: Константы, у которых должен быть ровно один модуль-владелец.
_SINGLE_SOURCE = (
    'FIRST_ERROR_STATUS',
    'MAX_RESULTS_PER_CALL',
    'MAX_SEARCH_DOMAINS',
    'MAX_SEARCH_QUERY_CHARS',
    'MAX_DECISION_COMMENT_CHARS',
    'MAX_IDEMPOTENCY_KEY_CHARS',
    'MAX_NEXT_LENGTH',
    'MAX_PATCH_CHARS',
    'MAX_QUEUED_MESSAGE_CHARS',
    'MAX_RATIONALE_CHARS',
    'MAX_REDIRECTS',
    'MAX_TEXT_CHARS',
    'MAX_RESULT_TITLE_CHARS',
    'MAX_TURN_PROMPT_CHARS',
    'MAX_URL_CHARS',
    'PROVIDER_ID_PATTERN',
    'THINK_MAX_CALLS_PER_TURN',
    'THINK_MAX_THOUGHT_CHARS',
    'TRUTHY_VALUES',
)


def _sources() -> list[Path]:
    return [path for path in sorted(_SRC.rglob('*.py')) if '__pycache__' not in str(path)]


def test_shared_limit_is_declared_once() -> None:
    """У общего предела ровно одно объявление на модуль-владелец."""
    offenders: list[str] = []
    for name in _SINGLE_SOURCE:
        pattern = re.compile(rf'^{name}\s*(?::[^=\n]+)?=', re.MULTILINE)
        owners = [
            str(path.relative_to(_ROOT)) for path in _sources() if pattern.search(path.read_text(encoding='utf-8'))
        ]
        if len(owners) != 1:
            offenders.append(f'{name}: {owners}')

    assert offenders == [], offenders


def test_error_detail_goes_through_one_helper() -> None:
    """Выдержка из исключения для лога не собирается вручную в слоях."""
    offenders: list[str] = []
    for path in _sources():
        if path.name == 'detail.py':
            continue
        text = path.read_text(encoding='utf-8')
        if re.search(r'mask_text\(str\(exc\)\)\[:', text):
            offenders.append(str(path.relative_to(_ROOT)))

    assert offenders == [], offenders


def test_write_limits_reuse_application_bounds() -> None:
    """HTTP-пределы write-слоя — те же объекты, что у прикладных сценариев."""
    from src.application.approvals import limits as approval_limits  # noqa: PLC0415 - проверяется именно связь модулей
    from src.application.runs import queue, turn  # noqa: PLC0415 - проверяется именно связь модулей
    from src.ui_reflex.api import limits as api_limits  # noqa: PLC0415 - проверяется именно связь модулей
    from src.ui_reflex.api.writes import limits as write_limits  # noqa: PLC0415 - проверяется именно связь модулей

    assert write_limits.MAX_QUEUE_MESSAGE_CHARS is queue.MAX_QUEUED_MESSAGE_CHARS
    assert write_limits.MAX_TURN_PROMPT_CHARS is turn.MAX_TURN_PROMPT_CHARS
    assert write_limits.MAX_IDEMPOTENCY_KEY_CHARS is api_limits.MAX_IDEMPOTENCY_KEY_CHARS
    assert write_limits.MAX_DECISION_COMMENT_CHARS is approval_limits.MAX_DECISION_COMMENT_CHARS


def test_search_schema_policy_and_config_share_limits() -> None:
    """Схема инструмента, SearchPolicy и SearchConfig берут лимиты из одного модуля."""
    from src.application.search import limits as search_limits  # noqa: PLC0415 - проверяется связь модулей
    from src.application.search.service import SearchPolicy  # noqa: PLC0415 - проверяется связь модулей
    from src.bootstrap.tools.search_tools import SearchArgs  # noqa: PLC0415 - проверяется связь модулей
    from src.infrastructure.search.settings import SearchConfig  # noqa: PLC0415 - проверяется связь модулей

    policy = SearchPolicy()
    schema = SearchArgs.model_json_schema()
    properties = schema['properties']

    assert policy.max_query_chars == search_limits.DEFAULT_MAX_SEARCH_QUERY_CHARS
    assert policy.results_per_call == search_limits.DEFAULT_RESULTS_PER_CALL
    assert SearchConfig.model_fields['max_query_chars'].default == search_limits.DEFAULT_MAX_SEARCH_QUERY_CHARS
    assert properties['query']['maxLength'] == search_limits.MAX_SEARCH_QUERY_CHARS
    assert properties['include_domains']['maxItems'] == search_limits.MAX_SEARCH_DOMAINS
