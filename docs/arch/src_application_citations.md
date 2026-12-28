# Citations ответа (`src/application/citations.py`)

> Проверяемые ссылки на источники под ответом ассистента и owner-scoped чтение
> деталей для Evidence Drawer. Модуль не импортирует UI и фреймворки; разбор
> ссылок — `citation_refs.py`, bounded-санитизация — `citation_text.py`,
> DTO/порты — `citation_models.py`, owner-scoped резолвер —
> `citation_resolver.py`.

## Контракт

`CitationPayload` (`src/application/events.py`) и `Citation` — только три поля:

- `kind` из закрытого набора: платформенный источник один — `memory`;
- `status` — `confirmed`, без процентов уверенности и без свободного текста;
- канонический `ref`: `memory:<path>@rev<N>` — путь проверяется правилами
  домена памяти (`normalize_memory_path`), `N` — положительный номер ревизии.

`message.final` несёт `citations: NotRequired[list[CitationPayload]]`;
`citations_from_metadata`/`citations_from_message_final` строго проверяют поля,
отбрасывают лишние ключи, битые значения и дубликаты, держат лимит
`MAX_CITATIONS_PER_MESSAGE = 8`. `MessageRecord.citations` читает
`app.messages.metadata.citations` без новой колонки/таблицы.

## Producer: run-scoped ledger

`RegistryRunExecutor` создаёт ledger на запуск. `_ProjectionAccumulator`
собирает кандидатов только из успешных (`status=ok`, без `error_code`)
структурированных результатов allowlist-инструментов — `search_memory`
(остальные инструменты и их аргументы кандидатов не порождают). Текст и
аргументы модели не читаются; неизвестные инструменты, ошибки,
`approval_pending`, отклонение и невалидные форматы кандидатов не дают.
Кандидаты дедуплицируются по `(kind, ref)`, лимит ledger'а —
`MAX_CITATION_CANDIDATES = 32`.

Перед `message.final` исполнитель вызывает `verified_citations`
(`src/infrastructure/agent_runtime/citation_payloads.py`) с owner-scoped
`CitationVerifierPort`: `OwnerScopedCitationResolver` заново читает владельца и
актуальную ревизию памяти. Проверка идёт одним ограниченным по времени
батчем: `CITATION_VERIFY_TIMEOUT_SECONDS = 5.0` вокруг всего батча, не более
32 кандидатов; таймаут или исключение любого кандидата отменяет весь батч и
возвращает пустой набор (никаких частично принятых citations), финальный ответ
не ломается. Отказ/`None`/чужой контракт конкретного кандидата его пропускают;
без резолвера citations не эмитятся (`WARNING` без ref/текста/PII). Логи
отмены/отказов несут только `run_id`/`count`/`kind`/`reason`/`error_type` без
ref, текста и PII.

Проекция применяет единую границу текущего запуска к каждому `values`-снимку.
Стартовый `HumanMessage` хода получает серверный id `sisyphus:turn:<run_id>`,
который переживает checkpoint-resume, steer и HITL-resume в checkpoint; для
старых checkpoint без маркера используются собранный prompt хода и исходный
prompt запуска из `app.run_inputs` (`turn_prompt`), а legacy-эвристика
«финальный AI + Human» остаётся последним fallback. Поэтому resume после
failed/degraded/cancel без финального AI, повтор одинакового prompt и очередь
не захватывают старые tool-результаты; текущие вызовы до/после очереди и
HITL-resume не теряются и не дублируются.

`ToolMessage` принимается только для `call_id`, зарегистрированного в
`ai.tool_calls` текущего сегмента: неизвестный `call_id` или чужой `name`
пропускается без tool-событий/citations и без payload/ref/PII в логе; `_prime`
на resume регистрирует и восстанавливает кандидатов только таких вызовов.
Non-JSON/скаляр/список результата, лишние поля ACI-envelope и инструмент вне
allowlist citations не дают. Citations — статус источника, а не полнота ответа:
у `degraded` с непустым финальным текстом они публикуются; пустой/пробельный
или ошибочный ответ и HITL-пауза `message.final` с citations не получают.

Стоимость чтений ограничена батчевым кэшем на один вызов `verified_citations`:
`OwnerScopedCitationResolver.verify_many` делит один `_VerifyCache` на всех
кандидатов (активный снимок памяти), а `resolve_detail()` использует такой же
эфемерный кэш на один запрос. Кэш не хранится в резолвере или контейнере,
поэтому обновления источника и смена владельца видны со следующего вызова.

Worker сохраняет citations из последнего `message.final` текущей попытки/потока
в `app.messages.metadata.citations` атомарно с финальным ответом (и в
fallback-пути); журнал запуска для citations не сканируется и прошлые attempts
не наследуются. Сбой разбора citations опускает их целиком, финальный ответ
сохраняется; повторная финализация идемпотентна. `ChatView`/wire-DTO/история
восстанавливают ссылки после reload только при непустом списке. Share-срез
(`GetSharedConversationQuery` и `SharedChatState`) metadata не раскрывает:
citations в `/share` отсутствуют.

## Owner-scoped детали

`GetCitationDetailQuery` (container-surface `get_citation_detail_query`) через
`OwnerScopedCitationResolver` возвращает `CitationDetailView`:

- `kind`, `ref`, `status` (`confirmed|changed|unavailable`),
- `label`, bounded `excerpt` (≤600 символов, plain text), `truncated`.

Каждый полученный от порта объект проходит fail-closed проверку `_owned(obj,
owner)`: при наличии `user_id` он обязан совпасть с владельцем; объекты без
поля владельца допустимы только как результат owner-scoped метода порта.
«Злой порт», вернувший чужой объект, даёт единый `unavailable`.

Статусы:

- `confirmed` — владелец совпал, активная ревизия памяти равна `N` и файл пути
  есть в снимке;
- `changed` — ревизия памяти ушла вперёд (`N` не равна активной ревизии);
  `excerpt` всегда пустой, `label` безопасный (путь), старый ref не
  подменяется новым текстом;
- `unavailable` — чужая/отсутствующая/удалённая/отозванная/выключенная
  память, неподдерживаемый/невалидный ref; `label`/`excerpt` пустые, единый
  ответ без раскрытия существования.

### Санитизация excerpt/label

Вход ограничивается окном до обработки (≤8000 символов), затем
`sanitize_untrusted_text` удаляет управляющие/zero-width/bidi/Unicode tags,
HTML-подобные блоки/теги/комментарии и опасные схемы (`javascript:`,
`vbscript:`, `data:`) обезвреживаются. `scan_text` проверяет очищенный текст:
при вердикте не `ALLOW` `excerpt` остаётся пустым, пишется `WARNING`
(`event=citation_text_blocked`, `kind`, `field`, `rule_ids`, `score`) без текста,
ref и PII. `label` ограничен 160 символами, `excerpt` — 600; `truncated` честно
сообщает об обрезке. UI рендерит excerpt только как plain text.

## HTTP и UI

`GET /api/v1/citations/detail?kind=&ref=` доступен только аутентифицированному
principal (сессия или CLI Bearer), `user_id` и лишние query-параметры не
читаются; ответ — закрытый `CitationDetailView` с `Cache-Control: no-store` на
всех ветках. Ошибки параметров — `422 invalid_command`, чужой/неизвестный
источник — `200 unavailable`. UI: `blocks/citations.py` (чипы источников с
`data-citation-*`, только у ответа ассистента без share) и
`chat/citation_state.py` + `chat/components_citations.py` (controlled
Radix-шторка Evidence Drawer: загрузка/ошибка с повтором/три статуса,
plain-text excerpt, закрытие по Escape/клику вне/кнопке с возвратом фокуса,
transient-поля без localStorage). Контракт маршрута —
[src_ui_reflex](./src_ui_reflex.md), угрозы — [security](./security.md).

## Тесты

- `tests/unit/application/test_citations.py` — закрытый контракт, allowlist-
  кандидаты, дедуп/лимит, owner-scoped детали;
- `tests/unit/application/test_w6a_citations_hardening.py` — canonical ref,
  owner A/B и злой порт, stale revision, deleted/disabled, sanitizer, atomic
  timeout, cache;
- `tests/unit/test_citation_ledger.py` — producer в executor (маркер хода/resume
  после отмены без финала, повтор prompt/очередь, forged ToolMessage, non-JSON/
  лишние поля, degraded-политика) и `metadata.citations` текущей попытки;
- `tests/unit/ui_reflex/test_projection_citations.py`,
  `tests/unit/ui_reflex/test_share_citations.py` — проекция/wire и share;
- `tests/unit/ui_reflex/test_w6_citations_ui.py` — чипы, шторка и статусы;
- `tests/contract/test_event_payloads.py`, `tests/contract/test_view_wire.py`,
  `tests/contract/test_citation_surface.py`;
- `tests/integration/test_postgres_message_citations.py`,
  `tests/integration/test_postgres_citations_hardening.py` — metadata,
  owner-scoped детали, A/B/удаление/sentinel и stale revision на PostgreSQL.
