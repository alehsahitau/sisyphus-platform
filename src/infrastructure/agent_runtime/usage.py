"""Run-scoped учёт токенов родителя и вложенных графов (pre-action ревьюер).

`UsageLedger` собирает usage-метаданные сообщений родителя и ревьюера в одном
месте: ключ дедупликации — стабильный `message.id` либо хэш usage-метаданных,
поэтому один и тот же ответ, пришедший потоком `messages`, снимком `values`
или из состояния ревьюера, считается один раз. Токены раскладываются по
бакетам `(provider, model)`; отдельно хранится root-часть родителя, по которой
считается стоимость текущего запуска по тарифу `config/llm.toml`.

Стоимость ревьюера пока не включается в общий `cost_usd` запуска: бакеты и
`price_hook` подготовлены для расчёта, но при другом provider или model
родителя тариф и итог не сходятся с уже существующей стоимостью родителя.
Ограничение снимается отдельным изменением, когда появится единый контракт
стоимости по бакетам. Async-воркеры — отдельные durable-запуски: их usage
агрегируется по `root_run_id`, а не прибавляется к строке родителя.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from src.agent_core.models.settings import ModelPricingSection

    type UsagePriceHook = Callable[[str, str], ModelPricingSection | None]
    type BudgetExceededHook = Callable[[str], None]

type UsageScope = Literal['root', 'subagent']

_USAGE_INPUT_KEYS: tuple[str, ...] = ('input_tokens', 'prompt_tokens')
_USAGE_OUTPUT_KEYS: tuple[str, ...] = ('output_tokens', 'completion_tokens')
_USAGE_TOTAL_KEYS: tuple[str, ...] = ('total_tokens',)
_USAGE_KEYS: tuple[str, ...] = (*_USAGE_INPUT_KEYS, *_USAGE_OUTPUT_KEYS, *_USAGE_TOTAL_KEYS)

_AUTO_MESSAGE_ID_PREFIX = 'lc_'
_STABLE_RUN_ID_PREFIX = 'lc_run-'


def is_generated_message_id(value: Any) -> bool:
    """Отличить auto-id langchain-core от id провайдера или run-id."""
    return (
        isinstance(value, str)
        and value.startswith(_AUTO_MESSAGE_ID_PREFIX)
        and not value.startswith(_STABLE_RUN_ID_PREFIX)
    )


def message_usage_map(message: Any) -> Mapping[str, Any] | None:
    """Вернуть usage-метаданные сообщения: `usage_metadata` или `response_metadata.token_usage`."""
    usage = getattr(message, 'usage_metadata', None)
    if not isinstance(usage, Mapping) or not usage:
        response_meta = getattr(message, 'response_metadata', None)
        token_usage = response_meta.get('token_usage') if isinstance(response_meta, Mapping) else None
        if isinstance(token_usage, Mapping) and token_usage:
            return token_usage
    return usage if isinstance(usage, Mapping) else None


def usage_tokens(usage: Mapping[str, Any] | None) -> tuple[int, int, int] | None:
    """Извлечь `(input, output, total)` из usage-метаданных; без известных ключей — `None`."""
    if not isinstance(usage, Mapping) or not any(key in usage for key in _USAGE_KEYS):
        return None
    input_tokens = int(_first_value(usage, _USAGE_INPUT_KEYS) or 0)
    output_tokens = int(_first_value(usage, _USAGE_OUTPUT_KEYS) or 0)
    total = int(_first_value(usage, _USAGE_TOTAL_KEYS) or (input_tokens + output_tokens))
    return input_tokens, output_tokens, total


def _optional_token_count(value: Any) -> int | None:
    """Привести значение токенов к неотрицательному int либо вернуть `None`."""
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        parsed = int(value)
    except TypeError, ValueError, OverflowError:
        return None
    return parsed if parsed >= 0 else None


def optional_usage_input_tokens(usage: Mapping[str, Any] | None) -> int | None:
    """Вернуть достоверный положительный `input_tokens` либо `None` (неизвестно)."""
    if not isinstance(usage, Mapping):
        return None
    raw = _first_value(usage, _USAGE_INPUT_KEYS)
    count = _optional_token_count(raw)
    return count if count is not None and count > 0 else None


def _optional_cache_read_from_input_details(details: Any) -> int | None:
    """Суммировать поля `*cache_read` из `input_token_details` при их наличии."""
    if not isinstance(details, Mapping):
        return None
    found = False
    total = 0
    for key, value in details.items():
        normalized = str(key).lower()
        if normalized != 'cache_read' and not normalized.endswith('_cache_read'):
            continue
        parsed = _optional_token_count(value)
        if parsed is not None:
            total += parsed
            found = True
    return total if found else None


def _sum_optional_fields(source: Mapping[str, Any], keys: tuple[str, ...]) -> tuple[int, bool]:
    """Суммировать явно присутствующие неотрицательные целые поля."""
    total = 0
    found = False
    for key in keys:
        if key not in source:
            continue
        parsed = _optional_token_count(source.get(key))
        if parsed is not None:
            total += parsed
            found = True
    return total, found


def optional_usage_cache_read_tokens(usage: Mapping[str, Any] | None) -> int | None:
    """Вернуть `cache_read` при наличии поля провайдера; при отсутствии — `None`.

    Отличает явный `0` (холодный кэш) от отсутствия телеметрии кэша (`None`).
    """
    if not isinstance(usage, Mapping):
        return None
    from_details = _optional_cache_read_from_input_details(usage.get('input_token_details'))
    if from_details is not None:
        return from_details
    total, found = _sum_optional_fields(usage, ('cache_read_input_tokens', 'prompt_cache_hit_tokens', 'cache_read'))
    for details_key in ('prompt_tokens_details', 'input_tokens_details'):
        block = usage.get(details_key)
        if isinstance(block, Mapping):
            sub_total, sub_found = _sum_optional_fields(block, ('cached_tokens', 'cache_read'))
            total += sub_total
            found = found or sub_found
    return total if found else None


def _is_summarization_message(message: Any) -> bool:
    """Проверить, относится ли сообщение к служебному вызову суммаризации."""
    additional = getattr(message, 'additional_kwargs', None)
    return isinstance(additional, Mapping) and bool(additional.get('lc_source') == 'summarization')


def _is_summarization_source(source: Any) -> bool:
    """Проверить, помечен ли источник записи как служебный вызов суммаризации."""
    if source == 'summarization':
        return True
    return isinstance(source, tuple) and bool(source) and bool(source[0] == 'summarization')


@dataclass(frozen=True, slots=True)
class LatestContextUsage:
    """Последняя достоверная оценка контекста корневой модели (не суммарный расход)."""

    input_tokens: int | None
    cache_read_tokens: int | None
    provider: str
    model: str


def _token_count(value: Any) -> int:
    """Безопасно привести значение токенов к неотрицательному int."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0
    try:
        return max(0, int(value))
    except TypeError, ValueError, OverflowError:
        return 0


def _normalized_cache_tokens(details: Mapping[str, Any]) -> tuple[int, int]:
    """Извлечь cache-токены из `input_token_details` с tier-префиксами и TTL-полями."""
    read_tokens = 0
    creation_tokens = 0
    for key, value in details.items():
        normalized = str(key).lower()
        if normalized == 'cache_read' or normalized.endswith('_cache_read'):
            read_tokens += _token_count(value)
        elif normalized == 'cache_creation' or normalized.endswith('_cache_creation'):
            creation_tokens += _token_count(value)
    if creation_tokens == 0:
        creation_tokens = _token_count(details.get('ephemeral_5m_input_tokens')) + _token_count(
            details.get('ephemeral_1h_input_tokens')
        )
    return read_tokens, creation_tokens


def _raw_cache_tokens(usage: Mapping[str, Any]) -> tuple[int, int]:
    """Извлечь cache-токены из сырых usage-полей OpenAI/Anthropic/DeepSeek."""
    read_tokens = (
        _token_count(usage.get('cache_read_input_tokens'))
        + _token_count(usage.get('prompt_cache_hit_tokens'))
        + _token_count(usage.get('cache_read'))
    )
    creation_tokens = _token_count(usage.get('cache_creation_input_tokens'))
    for details_key in ('prompt_tokens_details', 'input_tokens_details'):
        block = usage.get(details_key)
        if not isinstance(block, Mapping):
            continue
        read_tokens += _token_count(block.get('cached_tokens')) + _token_count(block.get('cache_read'))
        creation_tokens += _token_count(block.get('cache_write_tokens')) + _token_count(block.get('cache_creation'))
    if creation_tokens == 0:
        cache_creation_block = usage.get('cache_creation')
        if isinstance(cache_creation_block, Mapping):
            creation_tokens = _token_count(cache_creation_block.get('ephemeral_5m_input_tokens')) + _token_count(
                cache_creation_block.get('ephemeral_1h_input_tokens')
            )
        else:
            creation_tokens = _token_count(cache_creation_block)
    return read_tokens, creation_tokens


def usage_cache_tokens(usage: Mapping[str, Any] | None) -> tuple[int, int]:
    """Извлечь `(cache_read, cache_creation)` из usage-метаданных LangChain или провайдера.

    Поддерживаются нормализованные `input_token_details` (`cache_read`,
    `cache_creation`, tier-префиксы и TTL-поля Anthropic), а также сырые
    `prompt_tokens_details`/`input_tokens_details` и поля usage Anthropic/DeepSeek.
    """
    if not isinstance(usage, Mapping):
        return 0, 0
    details = usage.get('input_token_details')
    if isinstance(details, Mapping):
        return _normalized_cache_tokens(details)
    return _raw_cache_tokens(usage)


def _first_value(usage: Mapping[str, Any], keys: tuple[str, ...]) -> Any:
    """Вернуть первое присутствующее значение из списка ключей."""
    for key in keys:
        if key in usage:
            return usage.get(key)
    return None


def message_usage_key(message: Any, usage: Mapping[str, Any] | None = None, *, source: Any = None) -> Any:
    """Ключ дедупликации usage: стабильный `message.id` либо хэш usage в рамках source."""
    message_id = getattr(message, 'id', None)
    if isinstance(message_id, str) and message_id and not is_generated_message_id(message_id):
        return ('id', message_id)
    usage_map = usage if usage is not None else message_usage_map(message)
    items = tuple(sorted((str(key), str(value)) for key, value in (usage_map or {}).items()))
    if source is None:
        return ('usage', items)
    return ('usage', source, items)


def message_dedup_key(message: Any, usage: Mapping[str, Any] | None = None) -> Any:
    """Ключ дедупликации сообщения: id либо содержимое и usage (для auto-id)."""
    message_id = getattr(message, 'id', None)
    if isinstance(message_id, str) and message_id and not is_generated_message_id(message_id):
        return message_id
    usage_map = usage if usage is not None else message_usage_map(message)
    return (
        'content',
        str(getattr(message, 'content', ''))[:200],
        tuple(sorted((str(key), str(value)) for key, value in (usage_map or {}).items())),
    )


def _message_usage_target(message: Any, *, provider: str, model: str) -> tuple[str, str]:
    """Уточнить provider/model ответа по `response_metadata`, иначе вернуть переданные."""
    response_meta = getattr(message, 'response_metadata', None)
    resolved_provider: str = provider
    resolved_model: str = model
    if not isinstance(response_meta, Mapping):
        return resolved_provider, resolved_model
    for key in ('model_provider', 'provider'):
        raw = response_meta.get(key)
        if isinstance(raw, str) and raw.strip():
            resolved_provider = str(raw).strip()
            break
    for key in ('model_name', 'model', 'model_id'):
        raw = response_meta.get(key)
        if isinstance(raw, str) and raw.strip():
            resolved_model = str(raw).strip()
            break
    return resolved_provider, resolved_model


@dataclass(slots=True)
class UsageBucket:
    """Токены одного `(provider, model)` в рамках запуска."""

    provider: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0

    def add(
        self,
        input_tokens: int,
        output_tokens: int,
        total_tokens: int,
        *,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
    ) -> None:
        """Добавить токены в бакет."""
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.total_tokens += total_tokens
        self.cache_read_tokens += cache_read_tokens
        self.cache_creation_tokens += cache_creation_tokens

    def payload(self) -> dict[str, int]:
        """Вернуть токены бакета в форме usage-payload."""
        payload = {
            'input_tokens': self.input_tokens,
            'output_tokens': self.output_tokens,
            'total_tokens': self.total_tokens,
        }
        if self.cache_read_tokens:
            payload['cache_read_tokens'] = self.cache_read_tokens
        if self.cache_creation_tokens:
            payload['cache_creation_tokens'] = self.cache_creation_tokens
        return payload


class UsageLedger:
    """Run-scoped накопитель usage родителя и субагентов.

    Args:
        max_total_tokens: Мягкий лимит запуска; превышение вызывает `on_budget_exceeded`.
        price_hook: Резолвер тарифа для будущего расчёта стоимости субагентских бакетов.
        on_budget_exceeded: Колбэк пометки деградации (`token_budget`) при превышении лимита.
    """

    def __init__(
        self,
        *,
        max_total_tokens: int | None = None,
        price_hook: UsagePriceHook | None = None,
        on_budget_exceeded: BudgetExceededHook | None = None,
    ) -> None:
        """Инициализировать пустой ledger запуска."""
        self.buckets: dict[tuple[str, str], UsageBucket] = {}
        self._max_total_tokens = max_total_tokens
        self._price_hook = price_hook
        self._on_budget_exceeded = on_budget_exceeded
        self._budget_marked = False
        self._seen: set[Any] = set()
        self._input_tokens = 0
        self._output_tokens = 0
        self._total_tokens = 0
        self._cache_read_tokens = 0
        self._cache_creation_tokens = 0
        self._root_input_tokens = 0
        self._root_output_tokens = 0
        self._root_total_tokens = 0
        self._latest_root_context: LatestContextUsage | None = None

    @property
    def latest_root_context(self) -> LatestContextUsage | None:
        """Последний достоверный снимок контекста корневой модели (без субагентов и seed)."""
        return self._latest_root_context

    @property
    def input_tokens(self) -> int:
        """Все входные токены запуска (родитель и субагенты)."""
        return self._input_tokens

    @property
    def output_tokens(self) -> int:
        """Все выходные токены запуска."""
        return self._output_tokens

    @property
    def total_tokens(self) -> int:
        """Все токены запуска."""
        return self._total_tokens

    @property
    def cache_read_tokens(self) -> int:
        """Входные токены запуска, прочитанные из prompt-кэша."""
        return self._cache_read_tokens

    @property
    def cache_creation_tokens(self) -> int:
        """Входные токены запуска, записанные в prompt-кэш."""
        return self._cache_creation_tokens

    @property
    def root_input_tokens(self) -> int:
        """Входные токены родителя для расчёта существующей стоимости запуска."""
        return self._root_input_tokens

    @property
    def root_output_tokens(self) -> int:
        """Выходные токены родителя для расчёта существующей стоимости запуска."""
        return self._root_output_tokens

    @property
    def root_total_tokens(self) -> int:
        """Токены родителя."""
        return self._root_total_tokens

    def usage_payload(self) -> dict[str, int] | None:
        """Вернуть суммарный usage запуска либо `None`, если токенов нет."""
        if not self._total_tokens:
            return None
        payload = {
            'input_tokens': self._input_tokens,
            'output_tokens': self._output_tokens,
            'total_tokens': self._total_tokens,
        }
        if self._cache_read_tokens:
            payload['cache_read_tokens'] = self._cache_read_tokens
        if self._cache_creation_tokens:
            payload['cache_creation_tokens'] = self._cache_creation_tokens
        return payload

    def record_message(
        self,
        message: Any,
        *,
        provider: str,
        model: str,
        scope: UsageScope = 'root',
        source: Any = None,
    ) -> bool:
        """Учесть usage сообщения с дедупликацией; вернуть `True`, если оно новое.

        Args:
            message: Сообщение LangChain с `usage_metadata`/`response_metadata`.
            provider: Провайдер по умолчанию для графа, откуда пришло сообщение.
            model: Модель по умолчанию; фактическая берётся из `response_metadata`.
            scope: `root` для родителя, `subagent` для делегированного графа.
            source: Область дедупликации для сообщений без стабильного id: один
                вызов субагента не схлопывает usage другого вызова или родителя.
        """
        usage_map = message_usage_map(message)
        tokens = usage_tokens(usage_map)
        if usage_map is None or tokens is None:
            return False
        key = message_usage_key(message, usage_map, source=(scope, source))
        if key in self._seen:
            return False
        self._seen.add(key)
        resolved_provider, resolved_model = _message_usage_target(message, provider=provider, model=model)
        input_tokens, output_tokens, total_tokens = tokens
        cache_read_tokens, cache_creation_tokens = usage_cache_tokens(usage_map)
        self._add(
            resolved_provider,
            resolved_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_creation_tokens=cache_creation_tokens,
            scope=scope,
            check_budget=True,
        )
        if scope == 'root' and not _is_summarization_source(source) and not _is_summarization_message(message):
            reliable_input = optional_usage_input_tokens(usage_map)
            reliable_cache_read = optional_usage_cache_read_tokens(usage_map)
            if reliable_input is not None or reliable_cache_read is not None:
                self._latest_root_context = LatestContextUsage(
                    input_tokens=reliable_input,
                    cache_read_tokens=reliable_cache_read,
                    provider=resolved_provider,
                    model=resolved_model,
                )
        return True

    def record_usage(  # noqa: PLR0913 - явные поля usage
        self,
        *,
        provider: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        total_tokens: int,
        dedup_key: Any,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        scope: UsageScope = 'root',
    ) -> bool:
        """Учесть готовые токены с явным ключом дедупликации."""
        if dedup_key in self._seen:
            return False
        self._seen.add(dedup_key)
        self._add(
            provider,
            model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_creation_tokens=cache_creation_tokens,
            scope=scope,
            check_budget=True,
        )
        return True

    def seed_root_usage(
        self,
        provider: str,
        model: str,
        usage: Mapping[str, int | float] | None,
    ) -> None:
        """Добавить usage предыдущих сегментов resume в бакет и root-итог."""
        if not usage:
            return
        input_tokens = int(usage.get('input_tokens') or 0)
        output_tokens = int(usage.get('output_tokens') or 0)
        total_tokens = int(usage.get('total_tokens') or 0)
        if not (input_tokens or output_tokens or total_tokens):
            return
        self._add(
            provider,
            model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            cache_read_tokens=int(usage.get('cache_read_tokens') or 0),
            cache_creation_tokens=int(usage.get('cache_creation_tokens') or 0),
            scope='root',
            check_budget=False,
        )

    def bucket_tokens(self, provider: str, model: str) -> dict[str, int] | None:
        """Вернуть токены бакета `(provider, model)` либо `None`."""
        bucket = self.buckets.get((provider, model))
        return bucket.payload() if bucket is not None else None

    def bucket_cost_usd(
        self,
        provider: str,
        model: str,
        *,
        price_hook: UsagePriceHook | None = None,
    ) -> float | None:
        """Оценить стоимость бакета по тарифу через переданный/сохранённый hook.

        Возвращает `None`, если тариф или hook недоступны. Это заготовка для
        посубагентного расчёта; общий `cost_usd` запуска по-прежнему считается
        только по root-токенам родителя.
        """
        hook = price_hook or self._price_hook
        if hook is None:
            return None
        price = hook(provider, model)
        if price is None:
            return None
        bucket = self.buckets.get((provider, model))
        if bucket is None:
            return 0.0
        return round(
            bucket.input_tokens / 1_000_000 * price.input_per_1m
            + bucket.output_tokens / 1_000_000 * price.output_per_1m,
            6,
        )

    def _add(  # noqa: PLR0913 - явные поля usage
        self,
        provider: str,
        model: str,
        *,
        input_tokens: int,
        output_tokens: int,
        total_tokens: int,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        scope: UsageScope,
        check_budget: bool,
    ) -> None:
        """Добавить токены в бакет, общий и root-итог и проверить мягкий лимит."""
        bucket = self.buckets.get((provider, model))
        if bucket is None:
            bucket = UsageBucket(provider=provider, model=model)
            self.buckets[(provider, model)] = bucket
        bucket.add(
            input_tokens,
            output_tokens,
            total_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_creation_tokens=cache_creation_tokens,
        )
        self._input_tokens += input_tokens
        self._output_tokens += output_tokens
        self._total_tokens += total_tokens
        self._cache_read_tokens += cache_read_tokens
        self._cache_creation_tokens += cache_creation_tokens
        if scope == 'root':
            self._root_input_tokens += input_tokens
            self._root_output_tokens += output_tokens
            self._root_total_tokens += total_tokens
        if (
            check_budget
            and self._max_total_tokens is not None
            and self._total_tokens > self._max_total_tokens
            and not self._budget_marked
        ):
            self._budget_marked = True
            if self._on_budget_exceeded is not None:
                self._on_budget_exceeded('token_budget')
