"""Оркестрация веб-поиска: один инструмент, два скрытых провайдера.

Правила:
    * агент не выбирает провайдера и не видит, что их два;
    * запрос длиннее `max_query_chars` отклоняется до вызова провайдера: длинный
      текст раздувает цену и риск утечки PII, а квота разговора не тратится;
    * Exa главенствует: каждый третий вызов уходит в ddgs, остальные — в Exa,
      пока не исчерпан `exa_calls_per_conversation`;
    * `search_type=wikipedia` обслуживает только ddgs-движок Википедии: Exa
      такой источник не поддерживает;
    * если провайдер критически отказал (ключ, кредиты, доступ), он выключается
      до конца жизни процесса, и работает второй;
    * транзиентные сбои открывают предохранитель после серии неудач на
      `circuit_cooldown_sec`, после чего провайдер снова пробуется.

Счётчик вызовов durable: его выдаёт `WebSearchUsagePort`, поэтому гонка двух
параллельных tool-вызовов не даёт обоим один и тот же слот.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from src.application.errors import InvalidCommandError, SourceUnavailableError
from src.application.search.dto import SearchResponse
from src.application.search.limits import (
    DEFAULT_CIRCUIT_COOLDOWN_SEC,
    DEFAULT_CIRCUIT_FAILURE_THRESHOLD,
    DEFAULT_EXA_CALLS_PER_CONVERSATION,
    DEFAULT_MAX_SEARCH_QUERY_CHARS,
    DEFAULT_RESULTS_PER_CALL,
    Freshness,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from src.application.search.ports import WebSearchProviderPort, WebSearchUsagePort

__all__ = ['SearchPolicy', 'WebSearchService']

#: Поддерживаемые типы поиска инструмента.
_SEARCH_TYPES: frozenset[str] = frozenset({'web', 'wikipedia'})


@dataclass(frozen=True, slots=True)
class SearchPolicy:
    """Политика чередования и предохранителей.

    Attributes:
        exa_calls_per_conversation: Сколько раз Exa разрешён в разговоре.
        results_per_call: Сколько результатов запрашивать у провайдера.
        max_query_chars: Верхняя граница текста запроса: длинный запрос раздувает
            цену и риск утечки PII, поэтому отказ приходит до обращения к
            провайдеру и не тратит квоту разговора.
        circuit_failure_threshold: Серия неудач до открытия предохранителя.
        circuit_cooldown_sec: Пауза провайдера после открытия предохранителя.
    """

    exa_calls_per_conversation: int = DEFAULT_EXA_CALLS_PER_CONVERSATION
    results_per_call: int = DEFAULT_RESULTS_PER_CALL
    max_query_chars: int = DEFAULT_MAX_SEARCH_QUERY_CHARS
    circuit_failure_threshold: int = DEFAULT_CIRCUIT_FAILURE_THRESHOLD
    circuit_cooldown_sec: float = DEFAULT_CIRCUIT_COOLDOWN_SEC


@dataclass(slots=True)
class _Breaker:
    """Состояние предохранителя одного провайдера."""

    failures: int = 0
    open_until: float = 0.0
    permanent: bool = False


@dataclass(slots=True)
class WebSearchService:
    """Скрывает двух провайдеров за одним поисковым вызовом."""

    providers: Mapping[str, WebSearchProviderPort]
    usage: WebSearchUsagePort
    policy: SearchPolicy = field(default_factory=SearchPolicy)
    monotonic: Callable[[], float] = time.monotonic
    breakers: dict[str, _Breaker] = field(default_factory=dict)

    async def search(
        self,
        *,
        conversation_id: str,
        user_id: str,
        query: str,
        freshness: Freshness = 'any',
        include_domains: tuple[str, ...] = (),
        search_type: str = 'web',
    ) -> SearchResponse:
        """Выполнить поиск, выбрав провайдера по номеру вызова и состоянию.

        `search_type` — `web` (Exa и ddgs) или `wikipedia` (только
        энциклопедический движок ddgs; Exa такой источник не поддерживает).

        Raises:
            InvalidCommandError: Неизвестный `search_type` или запрос длиннее
                `policy.max_query_chars`.
            SourceUnavailableError: Нужные провайдеры недоступны.
            ForbiddenError: Разговор принадлежит другому пользователю.
        """
        if search_type not in _SEARCH_TYPES:
            raise InvalidCommandError(f'Неизвестный тип поиска: {search_type}.')
        if len(query) > self.policy.max_query_chars:
            raise InvalidCommandError(
                f'Поисковый запрос длиннее {self.policy.max_query_chars} символов: '
                'сузь его до ключевых слов без персональных данных.'
            )
        ordinal = await self.usage.claim(conversation_id=conversation_id, user_id=user_id)
        if search_type == 'wikipedia':
            return await self._search_wikipedia(
                query=query,
                ordinal=ordinal,
                max_results=self.policy.results_per_call,
            )
        last_error: SourceUnavailableError | None = None
        tried: list[str] = []
        empty: list[str] = []
        for name in self._order(ordinal):
            provider = self.providers.get(name)
            if provider is None or not provider.available() or self._is_open(name):
                continue
            try:
                results = await provider.search(
                    query,
                    max_results=self.policy.results_per_call,
                    freshness=freshness,
                    include_domains=include_domains,
                )
            except SourceUnavailableError as exc:
                last_error = exc
                self._record_failure(name, critical=bool(exc.details.get('critical')))
                continue
            self._record_success(name)
            tried.append(name)
            if results:
                return SearchResponse(results=results, provider=name, ordinal=ordinal, tried=tuple(tried))
            # Пустая страница выдачи не доказывает, что страниц нет: второй
            # провайдер отвечает по-своему, и его ответ дешевле ложного «пусто».
            empty.append(name)
        if empty:
            return SearchResponse(results=(), provider=empty[-1], ordinal=ordinal, tried=tuple(tried))
        raise SourceUnavailableError(
            'Веб-поиск временно недоступен.',
            details={
                'critical': False,
                'providers': [name for name in self.providers if self.providers[name].available()],
                'last_error': last_error.code if last_error is not None else '',
            },
        )

    def reset_breakers(self) -> None:
        """Сбросить предохранители (перезагрузка ключа, тесты)."""
        self.breakers.clear()

    def _order(self, ordinal: int) -> tuple[str, ...]:
        """Вернуть порядок провайдеров для номера вызова.

        Exa главенствует: каждый третий вызов уходит в ddgs, остальные — в Exa,
        пока не исчерпана квота. Число Exa-вызовов к номеру `n` — `n - n // 3`,
        поэтому квота проверяется без отдельного счётчика. Если предпочтительный
        провайдер выключен предохранителем, следующий в порядке получает вызов.
        """
        quota = self.policy.exa_calls_per_conversation
        if quota <= 0:
            return ('ddg',)
        within_quota = ordinal - ordinal // 3 <= quota
        preferred = 'exa' if within_quota and ordinal % 3 != 0 else 'ddg'
        other = 'ddg' if preferred == 'exa' else 'exa'
        return (preferred, other)

    async def _search_wikipedia(self, *, query: str, ordinal: int, max_results: int) -> SearchResponse:
        """Спросить энциклопедический движок ddgs без Exa и без резерва.

        Raises:
            SourceUnavailableError: ddgs выключен, отсутствует или не ответил.
        """
        provider = self.providers.get('ddg')
        if provider is None or not provider.available():
            raise SourceUnavailableError(
                'Википедия недоступна: бесплатный поисковый провайдер выключен.',
                details={'critical': False, 'providers': []},
            )
        try:
            results = await provider.search(
                query,
                max_results=max_results,
                freshness='any',
                include_domains=(),
                engine='wikipedia',
            )
        except SourceUnavailableError as exc:
            self._record_failure('ddg', critical=bool(exc.details.get('critical')))
            raise
        self._record_success('ddg')
        return SearchResponse(results=results, provider='ddg', ordinal=ordinal, tried=('ddg',))

    def _is_open(self, name: str) -> bool:
        """Открыт ли предохранитель провайдера."""
        state = self.breakers.get(name)
        if state is None:
            return False
        if state.permanent:
            return True
        return self.monotonic() < state.open_until

    def _record_failure(self, name: str, *, critical: bool) -> None:
        """Учесть неудачу; критическая выключает провайдер навсегда."""
        state = self.breakers.setdefault(name, _Breaker())
        state.failures += 1
        if critical:
            state.permanent = True
            return
        if state.failures >= self.policy.circuit_failure_threshold:
            state.failures = 0
            state.open_until = self.monotonic() + self.policy.circuit_cooldown_sec

    def _record_success(self, name: str) -> None:
        """Сбросить серию неудач после успешного вызова."""
        state = self.breakers.get(name)
        if state is not None and not state.permanent:
            state.failures = 0
