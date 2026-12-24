"""Настройки веб-поиска: два провайдера за одним инструментом.

Модуль описывает `SearchConfig` для `config/search.toml`. Ключ Exa — секрет:
он приходит из `SEARCH_EXA_API_KEY`/`EXA_API_KEY` или secrets-каталога и не
попадает в логи и дампы конфигурации. HTTP-политика (таймаут, попытки,
backoff, джиттер, TLS, пул) — в общем `HttpConfig`, а не в копиях провайдеров.

Политика чередования и предохранители живут в прикладном сервисе; здесь только
параметры провайдеров и границы повторов.

Example:
    ```python
    from src.infrastructure.search.settings import SearchConfig

    config = SearchConfig.load()
    config.exa_available  # True только при enabled, ключе и включённом флаге
    ```
"""

from __future__ import annotations

import os
from typing import ClassVar

from pydantic import Field, SecretStr, field_validator

from src.application.search.limits import (
    DEFAULT_CIRCUIT_COOLDOWN_SEC,
    DEFAULT_CIRCUIT_FAILURE_THRESHOLD,
    DEFAULT_EXA_CALLS_PER_CONVERSATION,
    DEFAULT_MAX_SEARCH_QUERY_CHARS,
    DEFAULT_RESULTS_PER_CALL,
    MAX_CIRCUIT_FAILURE_THRESHOLD,
    MAX_EXA_CALLS_PER_CONVERSATION,
    MAX_RESULTS_PER_CALL,
    MAX_SEARCH_QUERY_CHARS,
    MIN_SEARCH_QUERY_CHARS,
)
from src.infrastructure.config.app_config import BaseAppConfig
from src.infrastructure.config.secrets import decrypt_value

__all__ = ['SearchConfig']


class SearchConfig(BaseAppConfig):
    """Конфигурация поискового слоя (`config/search.toml`, префикс `SEARCH_`).

    Attributes:
        enabled: Включён ли поиск как инструмент агента.
        max_query_chars: Верхняя граница длины запроса; проверяется в
            `WebSearchService` до вызова провайдера, чтобы длинный запрос не
            раздувал цену и не тащил лишние PII.
        results_per_call: Сколько результатов запрашивать и отдавать модели.
        exa_enabled: Разрешён ли платный провайдер Exa.
        exa_api_key: Ключ Exa; при `None` ищется в `EXA_API_KEY`.
        exa_base_url: Endpoint Exa; проверяется как HTTPS.
        exa_calls_per_conversation: Сколько раз Exa разрешён в одном разговоре;
            Exa обслуживает все вызовы, кроме каждого третьего.
        ddg_enabled: Разрешён ли бесплатный провайдер ddgs.
        ddg_region: Регион ddgs (`wt-wt` — без региона).
        ddg_safesearch: Уровень безопасного поиска ddgs.
        ddg_backend: Основной движок ddgs; один движок вместо `auto`.
        ddg_fallback_backend: Движок на случай пустой выдачи основного: DuckDuckGo
            на части сетей отвечает бот-челленджем, и без резерва поиск всегда
            возвращал бы пусто. Пустая строка отключает резерв.
        ddg_wikipedia_region: Регион движка Википедии в виде `xx-yy`; из него
            берётся языковой поддомен, поэтому `wt-wt` недопустим.
        circuit_failure_threshold: Сколько подряд неудач открывают предохранитель.
        circuit_cooldown_sec: Пауза провайдера после открытия предохранителя.
    """

    model_config = BaseAppConfig.build_config(env_prefix='SEARCH_')

    config_files: ClassVar[tuple[str, ...]] = ('config/search.toml',)

    enabled: bool = True
    max_query_chars: int = Field(
        default=DEFAULT_MAX_SEARCH_QUERY_CHARS,
        ge=MIN_SEARCH_QUERY_CHARS,
        le=MAX_SEARCH_QUERY_CHARS,
    )
    results_per_call: int = Field(
        default=DEFAULT_RESULTS_PER_CALL,
        ge=1,
        le=MAX_RESULTS_PER_CALL,
    )

    exa_enabled: bool = False
    exa_api_key: SecretStr | None = None
    exa_base_url: str = 'https://api.exa.ai'
    exa_calls_per_conversation: int = Field(
        default=DEFAULT_EXA_CALLS_PER_CONVERSATION,
        ge=0,
        le=MAX_EXA_CALLS_PER_CONVERSATION,
    )

    ddg_enabled: bool = True
    ddg_region: str = Field(default='wt-wt', min_length=2, max_length=40)
    ddg_safesearch: str = Field(default='moderate', pattern=r'^(on|moderate|off)$')
    ddg_backend: str = Field(default='duckduckgo', min_length=2, max_length=40)
    ddg_fallback_backend: str = Field(default='yahoo', max_length=40)
    ddg_wikipedia_region: str = Field(default='ru-ru', pattern=r'^[a-z]{2}-[a-z]{2}$')

    circuit_failure_threshold: int = Field(
        default=DEFAULT_CIRCUIT_FAILURE_THRESHOLD,
        ge=1,
        le=MAX_CIRCUIT_FAILURE_THRESHOLD,
    )
    circuit_cooldown_sec: float = Field(default=DEFAULT_CIRCUIT_COOLDOWN_SEC, gt=0)

    @field_validator('exa_base_url')
    @classmethod
    def _require_https(cls, value: str) -> str:
        """Не разрешать открытый HTTP для платного API с ключом."""
        normalized = value.strip().rstrip('/')
        if not normalized.lower().startswith('https://'):
            raise ValueError('exa_base_url обязан начинаться с https://')
        return normalized

    @property
    def exa_api_key_value(self) -> str:
        """Вернуть ключ Exa из конфига или окружения (пустая строка, если нет)."""
        if self.exa_api_key is not None:
            return self.exa_api_key.get_secret_value().strip()
        # Алиас читается напрямую из окружения: значение может быть `enc:`.
        return decrypt_value(os.getenv('EXA_API_KEY', '').strip(), name='EXA_API_KEY')

    @property
    def exa_available(self) -> bool:
        """Можно ли вызывать Exa: включён и есть ключ."""
        return self.enabled and self.exa_enabled and bool(self.exa_api_key_value)

    @property
    def ddg_available(self) -> bool:
        """Можно ли вызывать ddgs."""
        return self.enabled and self.ddg_enabled

    def check_invariants(self) -> None:
        """Проверить, что хотя бы один провайдер доступен при включённом поиске.

        Raises:
            ValueError: Если поиск включён, но ни один провайдер не может работать.
        """
        if self.enabled and not (self.exa_available or self.ddg_available):
            raise ValueError('search.enabled=true, но ни Exa, ни ddgs не доступны')
