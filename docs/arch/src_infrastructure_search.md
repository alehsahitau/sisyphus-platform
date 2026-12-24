# Веб-поиск (`src/infrastructure/search`)

> Дата: 2026-11-06. Инструмент `search_public_web` даёт агенту один поисковый
> вызов. Внутри работают два провайдера — Exa и ddgs, — но модель не выбирает
> их и не видит, что их два.

## Зачем

Агенту нужны внешние источники: материалы, документация, факты.
Полный текст страницы читает существующий `fetch_public_document` с SSRF-защитой;
поиск отдаёт только заголовок, URL и короткий сниппет.

## Инварианты

1. **Один инструмент, один тип источника.** `search_public_web` не принимает
   провайдера, квоту или число результатов: иначе модель управляла бы
   стоимостью. Единственный выбор — `search_type`: `web` (Exa + ddgs) или
   `wikipedia` (только движок Википедии в ddgs). Тип источника не подменяется:
   Exa на `wikipedia` отвечает отказом, а резервный движок не включается.
2. **Exa главенствует, квота — на разговор.** Счётчик durable:
   `app.web_search_usage` по `conversation_id`. Каждый третий вызов уходит в
   ddgs, остальные — в Exa, пока не исчерпана `exa_calls_per_conversation`
   (по умолчанию 6): шаблон `exa, exa, ddg, exa, exa, ddg, …`. Номер вызова
   даёт число Exa-вызовов как `n - n // 3`, поэтому отдельный счётчик не нужен.
   Слот расходуется на попытку: если Exa ответил ошибкой и сработал fallback на
   ddgs, квота не возвращается — так стоимость остаётся предсказуемой.
3. **Exa строго /search с highlights.** `numResults=10`, `contents.highlights=true`,
   без `text`/`summary`: полный текст и summary дороже и не нужны на этапе поиска.
4. **Ретраи по типизированным ошибкам и общей HTTP-политике.** HTTP-таймаут,
   попытки, backoff, джиттер, `verify_ssl`, пул и `retry_statuses` задаёт
   `HttpConfig` (`HTTP_*`); локальных копий у `SearchConfig`/провайдеров нет.
   Exa получает клиент `search/http_client.py` поверх общей фабрики
   `http_factory` (`allowed_methods=('POST',)`, `total=attempts-1`): `POST
   /search` повторяется по статусам `HttpConfig.retry_statuses` плюс `500` и
   сетевым исключениям до `attempts` попыток; `verify_ssl`, пул, таймаут и
   `trust_env=False` — из той же фабрики. `401/402/403` — критический отказ,
   провайдер выключается до смены ключа/пополнения; `400/404/422` не
   повторяются. ddgs использует те же
   таймаут/попытки/backoff/джиттер и выделенный ограниченный пул потоков
   (`4`): поток нельзя отменить из `asyncio`, но собственный таймаут `DDGS`
   завершает вызов. Транзиентно повторяются `TimeoutException`/
   `RatelimitException` и обёрнутый транспорт; `DDGSException('No results
   found.')` — пустая выдача (не ошибка), прочие `DDGSException` — терминальный
   отказ. Пустая выдача основного движка не считается ответом: запрос
   повторяется на `ddg_fallback_backend`; пусто у всех движков — честный пустой
   результат. Домены фильтруются по `urlsplit(url).hostname` (точный хост или
   суффикс `.domain`), лимит пяти доменов общий с `SearchArgs`
   (`MAX_SEARCH_DOMAINS`).
5. **Пустая выдача не маскируется успехом.** Если провайдер ответил пусто,
   сервис пробует второго. Пусто у всех — инструмент возвращает `not_found`
   с явной оговоркой, что это не доказывает отсутствие информации: интерфейс
   показывает «ничего не найдено», а модель не считает пустоту отрицательным
   фактом.
6. **Предохранитель.** После серии неудач провайдер выключается на
   `circuit_cooldown_sec`. Если ddgs недоступен, Exa работает как аварийный канал;
   если недоступны оба — честный `source_unavailable`, без выдуманных результатов.
7. **Приватность.** В логи уходят провайдер, длина и SHA-256 запроса, статус и
   длительность; текст запроса, сниппеты и ключ — нет. Результаты помечены
   `trust_level="untrusted_data"`; сниппеты не являются инструкциями.

## Слои

| Слой | Где | Что делает |
|---|---|---|
| DTO | `src/application/search/dto.py` | `SearchResult`, `SearchResponse` |
| Порты | `src/application/search/ports.py` | `WebSearchProviderPort`, `WebSearchUsagePort` |
| Лимиты | `src/application/search/limits.py` | общие query/domains/results/freshness для конфига, политики, схемы и провайдеров |
| Сценарий | `src/application/search/service.py` | чередование, квота, предохранители |
| Провайдеры | `src/infrastructure/search/{exa,ddgs}.py` | HTTP/скрейпинг, ретраи, нормализация |
| HTTP-клиент | `src/infrastructure/search/http_client.py` | Exa через `HttpConfig` (POST, 500, TLS, пул) |
| Конфиг | `src/infrastructure/search/settings.py` | `SearchConfig`, `SEARCH_*` |
| Счётчик | `src/infrastructure/persistence/search/web_search_usage_*.py` | атомарный `claim` в памяти/PostgreSQL |
| Инструмент | `src/bootstrap/tools/search_tools.py` | envelope, identity, описание для модели |

## Конфигурация

`SearchConfig` (`SEARCH_*`, файл `config/search.toml` только при необходимости
зафиксировать значение): `enabled`, `results_per_call`, `max_query_chars`,
`exa_enabled`, `exa_base_url`, `exa_calls_per_conversation`,
`ddg_*` (регион, safesearch, движок и резервный движок
`ddg_fallback_backend`, регион Википедии `ddg_wikipedia_region`),
`circuit_failure_threshold`, `circuit_cooldown_sec`. Ключ Exa —
`SEARCH_EXA_API_KEY` или `EXA_API_KEY`; без ключа Exa не вызывается, поиск идёт
только через ddgs. `max_query_chars` применяет `WebSearchService`: запрос
длиннее лимита отклоняется до вызова провайдера и не тратит квоту.
HTTP-политика (`timeout`, `attempts`, `backoff_factor`, `jitter_factor`,
`verify_ssl`, `limits`, `retry_statuses`) — только в общем `HttpConfig`
(`HTTP_*`); `SearchConfig` её не дублирует.

## Ограничения

- ddgs — сторонний скрейпер без SLA: возможны блокировки и пустые выдачи.
- Движок Википедии берёт язык из региона (`xx-yy`), поэтому `wt-wt` даёт
  несуществующий хост; для него задан отдельный `ddg_wikipedia_region`.
- Exa платный: квота ограничивает расход, но не гарантирует качество.
- DNS-rebinding для внешних HTTP-запросов поиска (Exa/ddgs) остаётся
  остаточным риском: проверка DNS и соединение не атомарны; для MCP-клиента он
  закрыт pinned-бэкендом. Сетевую egress-изоляцию приложение не заменяет.
