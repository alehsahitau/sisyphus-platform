# Каталог событий запуска (`EventKind`, schema v1)

> Канонический источник: какие события существуют, кто их эмитит, кто читает,
> что попадает в `payload`, хранится ли событие в `app.run_events` и к какому
> классу данных относится. Конверт и инварианты доставки (`seq`, `event_id`,
> разрывы, exactly-once) — в [src_application](../arch/src_application.md).
> Классы данных и запреты — в [security](../arch/security.md#классы-данных-событий).

Статус `implemented` означает, что событие читается потребителем (для legacy
`delegation.*` — только старой историей); обычный producer для новых запусков
есть у всех implemented-событий, кроме `delegation.*`. `reserved` — `kind`
объявлен в закрытом каталоге, но producer/consumer отсутствуют; удалять и
переименовывать его нельзя.

`GET /api/v1/runs/{id}/events` и `GET /api/v1/conversations/{id}/snapshot`
отдают событие формой `EventEnvelope.to_dict()` без переупаковки. `events` —
внутренний/диагностический эндпоинт: тонкий клиент читает готовую view-модель
`GET /api/v1/conversations/{id}/view` и event-схем не знает. Пропуски `seq`
в журнале — штатный контракт, а не ошибка: дельты удаляются на терминале, клиент
дедуплицирует по `event_id`/`seq`, а при разрыве перечитывает диапазон или снимок.

## Обзор

| `kind` | Статус | Producer | Consumer | В журнале | Класс данных |
|---|---|---|---|---|---|
| `run.accepted` | implemented | `RunWorker` (claim) | UI-проекция статуса, worker-политика | да | телеметрия |
| `run.status` | implemented | `RunWorker` (resume) | UI-проекция статуса | да | телеметрия |
| `message.delta` | implemented | `RegistryRunExecutor`, батчи worker'а | UI-проекция чата | только в worker-режиме | содержимое разговора |
| `reasoning.delta` | implemented | `RegistryRunExecutor` (стрим модели и `think`) | UI-проекция чата | да | содержимое разговора |
| `message.final` | implemented | `RegistryRunExecutor` | UI-проекция чата | да | содержимое разговора |
| `tool.start` | implemented | `RegistryRunExecutor` | UI-проекция действий | да | телеметрия (allowlist) |
| `tool.result` | implemented | `RegistryRunExecutor` | UI-проекция действий | да | телеметрия (allowlist) |
| `tool.error` | implemented | `RegistryRunExecutor` | UI-проекция действий | да | телеметрия (allowlist) |
| `tool.detail` | implemented | `RegistryRunExecutor` (не-HITL tools) | раскрываемое превью в чате и «Истории» | да | превью инструмента (маскированное, с лимитами) |
| `delegation.start` | implemented | legacy: producer удалён (sync-делегирование) | UI-проекция действий (старые журналы) | да | телеметрия (allowlist) |
| `delegation.result` | implemented | legacy: producer удалён (sync-делегирование) | UI-проекция действий (старые журналы) | да | телеметрия (allowlist) |
| `delegation.delta` | implemented | legacy: producer удалён (sync-делегирование) | UI-проекция карточки субагента | да | содержимое разговора |
| `delegation.reasoning` | implemented | legacy: producer удалён (sync-делегирование) | UI-проекция карточки субагента | да | содержимое разговора |
| `delegation.status` | implemented | legacy: producer удалён (sync-делегирование) | UI-проекция карточки субагента | да | телеметрия |
| `delegation.interrupt` | reserved | нет (удалён вместе с sync-делегированием) | нет; `origin_subagent` читается из старых `app.proposals` | нет | телеметрия |
| `todos.updated` | implemented | `RegistryRunExecutor` | панель плана | да | содержимое разговора |
| `approval.requested` | implemented | `RegistryRunExecutor` | карточки HITL | да | ссылки на HITL-предложения |
| `approval.resolved` | implemented | `RunWorker` (claim resume) | UI-проекция чата (квитанция) | да | телеметрия (идентификаторы решений) |
| `artifact.reference` | reserved | — | — | — | — |
| `run.terminal` | implemented | executor, `RunWorker`, lifecycle/TTL, `reconcile_stale` | UI-проекция статуса и истории | да | телеметрия + содержимое разговора (`final_text`) |

«В журнале» — запись в `app.run_events`. `message.delta` пишет только worker:
дельты батчируются и сохраняются одним событием. Флаш срабатывает по порогу
символов или по интервалу от первого несохранённого фрагмента
(`SISYPHUS_WORKER_DELTA_FLUSH_MS`, по умолчанию 100 мс; `0` — только порог),
поэтому потолок частоты — примерно одно событие на запуск за интервал. В
терминальной транзакции дельты удаляются: финальный текст уже в
`message.final`/`app.messages`, а `run.terminal` и остальные семантические
события остаются. Номера `seq` удалённых дельт не переиспользуются: журнал
завершённого запуска приходит с пропусками, и это контракт, а не потеря.
Проекция продолжает с фактического номера и не считает такой пропуск ошибкой.

## Payload

Форма payload закреплена `TypedDict` в `src/application/events.py`; семейство
`tool.*` и `delegation.*` берёт типы из `src.application.tool_events`.
Реестр `PAYLOAD_TYPES` и `payload_type_for(kind)` связывают `EventKind` со
схемой, а объединение `EventPayload` — общий контракт producer/consumer.
Конверт остаётся JSON-совместимым словарём: `TypedDict` проверяет код, а не
сериализацию, поэтому `EventEnvelope.payload` на границе доставки не меняет
тип. Потребитель обязан сузить payload к схеме своего `kind` до чтения полей;
ключи проекции проверяет `tests/contract/test_event_payloads.py`, а
неаннотированный `payload` допускается только явным исключением с причиной.

| `kind` | Тип payload |
|---|---|
| `run.accepted` | `RunAcceptedPayload` |
| `run.status` | `RunStatusPayload` |
| `message.delta` | `MessageDeltaPayload` |
| `reasoning.delta` | `ReasoningDeltaPayload` |
| `message.final` | `MessageFinalPayload` (`text`, `citations?: list[CitationPayload]`) |
| `tool.start` | `ToolStartPayload` |
| `tool.result`, `tool.error` | `ToolResultPayload` |
| `tool.detail` | `ToolDetailPayload` |
| `delegation.start` | `DelegationStartPayload` |
| `delegation.result` | `DelegationResultPayload` |
| `delegation.delta` | `DelegationDeltaPayload` |
| `delegation.reasoning` | `DelegationReasoningPayload` |
| `delegation.status` | `DelegationStatusPayload` |
| `delegation.interrupt` | `DelegationInterruptPayload` |
| `todos.updated` | `TodosUpdatedPayload` |
| `approval.requested` | `ApprovalRequestedPayload` |
| `approval.resolved` | `ApprovalResolvedPayload` |
| `artifact.reference` | `ArtifactReferencePayload` (полей нет) |
| `run.terminal` | `RunTerminalPayload` |

### `run.accepted`

`status`, `agent_id`. Выбор агента уже проверен сервером, поэтому это
телеметрия, а не пользовательский ввод. Провайдер, модель и reasoning хранятся
в `RunRecord` и передаются исполнителю, а не в событии.

### `run.status`

`status`, `resumed` (при продолжении после HITL). Промежуточный статус не
заменяет `run.terminal`.

Поле `steering: true` в payload означает, что worker прервал текущий шаг ради
очереди сообщений и продолжит запуск с влитым контекстом; UI сбрасывает
недописанный ответ и начинает новый блок. Событие пишется только при реальной
доставке: если очередь уже влита middleware и новых сообщений нет, worker
снимает флаг и продолжает ход без `steering`, чтобы не сбрасывать ответ.

### `message.delta` / `message.final`

`text` — модельный текст ответа ассистента, а не содержимое карточки
инструмента. Поток `messages` отдаёт любое сообщение графа, включая
`ToolMessage`, поэтому исполнитель берёт текст только из AI-сообщений
(`AIMessage`/`AIMessageChunk`), а вывод инструмента остаётся в
`tool.result`/`tool.detail`. По той же причине деградация без модельного
текста не подставляет вывод инструмента в `final_text`.

`message.final` может нести необязательный `citations: list[CitationPayload]`
— проверенные сервером ссылки на источники ответа. `CitationPayload` закрыт
полями `kind`, `ref`, `status`: платформенный `kind` один — `memory`, `ref` —
канонический локатор `memory:<path>@rev<N>`, `status` — операционная категория
`confirmed` без процентов уверенности. Текста источника и PII в
событии нет: детали выдаёт owner-scoped `GetCitationDetailQuery` (формула и
статусы — [src_application_citations](../arch/src_application_citations.md)).
Producer — `RegistryRunExecutor`: run-scoped ledger собирает кандидатов только
из структурированных успешных результатов allowlist-инструмента
`search_memory`, а не из текста или аргументов модели; owner-scoped резолвер
перепроверяет владельца, существование и актуальную ревизию памяти. Батч
проверки ограничен 32 кандидатами и общим таймаутом
`CITATION_VERIFY_TIMEOUT_SECONDS = 5.0`: таймаут или исключение любого
кандидата отменяет весь батч (частичные citations не публикуются, финальный
ответ сохраняется). Дубликаты `(kind, ref)` схлопываются, на сообщение — не
больше 8 citations. Citations не эмитятся для неуспешных/пустых ответов и без
подключённого резолвера; при HITL-resume кандидаты текущего запуска
восстанавливаются из checkpoint без дублей и без citations прошлых ходов.
Граница хода — серверный id стартового `HumanMessage`
(`sisyphus:turn:<run_id>`), исходный `turn_prompt` из `app.run_inputs`
(fallback для старых checkpoint) и legacy-эвристика; resume после
failed/degraded/cancel без финального AI, повтор prompt и очередь старые
tool-результаты не захватывают. `ToolMessage` без зарегистрированного
`ai.tool_calls` вызова или с чужим `name` не даёт ни citations, ни
tool-событий (`WARNING` без payload/ref/PII). Citations — статус источника, не
полнота ответа: `degraded` с непустым текстом их сохраняет; пустой/пробельный
ответ, ошибка и HITL-пауза — нет. Worker сохраняет citations из последнего
`message.final` текущей попытки/потока в `app.messages.metadata.citations`,
поэтому после reload UI восстанавливает ссылки ответа; `/share/<token>`
sources не раскрывает.

`message.delta` закрывается по порогу символов или по интервалу ожидания, а
на остановке (cancel/steer/shutdown) worker дописывает хвост буфера; потеря
lease и удаление аккаунта хвост не пишут, потому что запись отклонит владение.
Это содержимое разговора: оно может содержать PII, поэтому не попадает в
логи и спаны, а журнал ограничен retention.

### `reasoning.delta`

`text` — фрагмент рассуждений корневого агента: унифицированные блоки
`content_blocks` с `type='reasoning'` (поле `reasoning`), фолбэк
`additional_kwargs['reasoning_content']` и аргумент `thought` внутреннего
инструмента `think`. Это содержимое разговора: может содержать PII, поэтому
не попадает в логи и спаны, а проекция показывает его сворачиваемым блоком
над ответом. В отличие от `message.delta`, событие не удаляется терминальной
транзакцией: после reload проекция восстанавливает рассуждения последнего
хода из журнала.

### `tool.start`

`call_id`, `tool`, `scope`, `attempt`, `affects`, `server_label`: `scope` — `root`
или идентификатор субагента; `affects` — проверка, которую закрывал инструмент
(`''` — неизвестно); `server_label` — санитизированное имя MCP-сервера
(≤ 32 символов, пусто для обычных инструментов). `attempt` в `tool.start` сейчас
равно `1`; фактическое число попыток подставляется в `tool.result`/`tool.error`.

### `tool.result` / `tool.error`

Поля `tool.start` плюс `outcome` (`ok`, `empty`, `error`, `cancelled`,
`unknown`), `duration_ms`, `error_code`, `retry` (`none`, `scheduled`,
`exhausted`). `error_code` приводится к закрытому каталогу; неизвестный код
становится `internal`. `not_found` передаётся как `outcome=empty`, а не как
ошибка. `tool.error` — только `outcome=error`.

Аргументы вызова, вывод инструмента, URL и тексты страниц в эти события не
попадают: это allowlist-поля из `src.application.tool_events`. `retry`
сейчас всегда `none`: политика повторов не публикует своё решение в событии.

### `tool.detail`

`call_id`, `tool`, `args_preview`, `result_preview`, `args_truncated`,
`result_truncated`, `preview_format` (`json`/`text`). Producer —
`RegistryRunExecutor` после `tool.result`/`tool.error`; consumer — проекция
действий чата и «Истории». Аргументы и результат уже замаскированы
`Masking`-правилами и ограничены (`1200`/`2000` символов). Событие не
эмитится для HITL-инструментов (`propose_*`, `write_todos`, `think` и все
имена из `interrupt_on`, включая MCP write):
их аргументы живут в `app.proposals` с отдельным ACL. `tool.detail` —
best-effort для живого стрима: вызовы, завершённые до HITL-interrupt, после
resume могут остаться без превью.

### `delegation.start` / `delegation.result`

Legacy-события синхронного делегирования: producer удалён вместе с sync-слоем,
новые запуски их не эмитят; чтение старых журналов UI и диагностики сохранено.
`call_id`, `subagent`, `scope`; у `delegation.result` ещё `outcome`,
`duration_ms`, `error_code`. Описание задания и ответ субагента не
передаются: в них может быть текст пользователя.

### `delegation.delta` / `delegation.reasoning`

Legacy-события стрима синхронного субагента; новые запуски их не эмитят.
`call_id`, `subagent`; у `delegation.delta` ещё `text` и `seq_in_agent`
(монотонный номер фрагмента внутри одного вызова), у
`delegation.reasoning` — `text` и `collapsed: true`. `text` обрезается до
2000 символов на фрагмент; это содержимое разговора, а не телеметрия.

### `delegation.status`

Legacy-событие жизненного цикла синхронного субагента; новые запуски его не
эмитят. `call_id`, `subagent`, `status` из каталога `running`, `waiting`,
`complete`, `error`, `cancelled`.

### `delegation.interrupt`

`reserved`: `call_id` и `subagent`. Событие больше не производится — обёртка
синхронного субагента удалена вместе с `delegation_events.py`. `origin_subagent`
в старых `app.proposals` остаётся полем чтения для завершения ранее созданных
предложений; новые HITL-предложения создаются без него.

### `todos.updated`

`todos` — снимок списка `{content, status}`. `content` формулирует модель по
задаче пользователя, поэтому это содержимое разговора, а не телеметрия.

### `approval.requested`

`proposal_ids` — идентификаторы durable-предложений. `before`/`after` живут в
`app.proposals` и в событие не копируются; UI читает их отдельным запросом с
проверкой владельца.

### `approval.resolved`

`proposal_ids` (в порядке `action_index` batch'а), `decisions` — отображение
`proposal_id → approve|reject`, `agent_id`. Комментарий пользователя (причина
отклонения) и пользовательские тексты в событие не попадают: квитанция —
телеметрия решений; причину отказа и отметку пользовательской правки UI читает
owner-scoped `GetProposalDecisionsQuery` из `app.decisions`. Producer —
`RunWorker` в момент resume: он легитимно владеет lease нового claim, а
частично решённый batch не резюмится, поэтому квитанция не появляется до
полного решения. UI-проекция чата показывает по событию компактную строку в
ленте и снимает решённые карточки; повторная запись того же batch'а (например,
после падения до продолжения графа) дедуплицируется проекцией.

### `run.terminal`

Обязательное `status`. Дополнительно, в зависимости от пути:

- `error: {code, message, details?}` — для `failed`, `cancelled` по причине
  (`account_deleted`) и `interrupted` с известной причиной (`graph_drained`);
  `message` не содержит PII, путей и секретов и UI не показывается: пользователь
  видит перевод `errors.<code>`, а `details.reason` (например, `invalid_key`,
  `rate_limited`, `unsupported_format`) уточняет подсказку через
  `error_reasons.<code>_<reason>`. Реестр кодов —
  `RUN_TERMINAL_ERROR_CODES` (`src/application/events.py`) и каталог i18n.
  `details` при срабатывании предохранителя шагов: `recursion_limit`,
  `model_call_count`, `tool_call_count`, `last_tool`,
  `last_tool_args_digest` (первые 16 hex), `agent_id`, `subagent`,
  `duration_ms`;
- `degraded_reason` — причина `degraded` из машинного реестра продюсеров:
  `budget_finalize`, `model_call_limit`, `tool_call_limit`, `stuck_loop`,
  `token_budget`, `time_budget`, `cost_budget`, `required_tool_unavailable`,
  `unconfirmed_write`, `tool_error`, `step_budget`, `subagent_step_budget`,
  `history_write_failed`; при `step_budget` в payload есть `diagnostics` с теми
  же полями, что `error.details`. Это коды, а не текст: UI переводит их своим
  каталогом;
- `usage`, `cost_usd`, `provider`, `model` — телеметрия и метрики накопленного
  расхода всего запуска (включая служебные вызовы суммаризации);
- `context: {input_tokens, context_window, cache_read_tokens, provider?, model?, compaction?}`
  (`RunContextPayload`) — последняя достоверная оценка контекста фактической
  корневой модели (отдельно от суммарного `usage`, без ревьюера, seed из
  resume и служебных вызовов суммаризации); эмитится при завершении хода и на
  паузе `awaiting_decision` для восстановления карточки инспектора после
  перезагрузки. Значение `null` означает неизвестное измерение и не равно нулю;
  явный `cache_read_tokens = 0` сохраняется как `0`; при смене модели
  (fallback/gearshift) `context_window` профиля обнуляется. Необязательное
  поле `compaction: {status, focus_applied, messages_compacted?, error_code?}`
  (`CompactionResultPayload`) фиксирует исход ручного `/compact [focus]`
  (`compacted`, `skipped_short_history`, `skipped_unsafe_boundary`,
  `skipped_duplicate`, `failed`) без текста фокуса и PII;
- `answer_caveat` — оговорка о невыполненной проверке;
- `final_text` — финальный ответ для восстановления истории (worker и resume);
  это содержимое разговора;
- `proposal_ids`, `interrupt_count`, `elapsed_sec` — пауза HITL.

`awaiting_decision` — не терминальный статус запуска, но `run.terminal`
фиксирует паузу с `proposal_ids` и бюджетом. `reconcile_stale` пишет
`run.terminal` для `interrupted(lease_expired)` и `failed(input_missing)` в той
же транзакции, что статус и `app.run_metrics`, поэтому журнал прерванных
запусков самодостаточен.

Отсутствующий или неизвестный `status` — нарушение контракта события, а не
успех: worker фиксирует `failed` с `error.code = runtime_contract`, чтобы потеря
поля не выдавалась за `completed` и не смешивалась с настоящим сбоем рантайма
(`internal`).

## Условия эмиссии

- Событие начала инструмента берётся из `tool_calls` модели, завершение — из
  `ToolMessage`; пара склеивается по `call_id`, параллельные вызовы одного
  инструмента не схлопываются. `ToolMessage` без зарегистрированного в
  `_started_tools` вызова или с чужим `name` пропускается: tool-события и
  кандидаты не эмитятся, лог не содержит payload/ref/PII.
- Внутренние инструменты рантайма (`write_todos`, `think`) не выдаются за
  действия: у плана собственное событие `todos.updated`, а заметка `think`
  уходит в `reasoning.delta`. Синхронный `task`/`task_*` удалён из графов;
  старые журналы с `delegation.*` остаются читаемыми UI, но новые события
  `delegation.*` не эмитятся. Async-делегирование идёт инструментами
  `*_async_task` и карточками фоновых задач.
- `tool.error` выбирается по `outcome == 'error'`; `unknown` остаётся
  `tool.result` и даёт оговорку к ответу.
- При повторном resume история вызовов «праймится» без повторной эмиссии,
  поэтому `tool.start` не дублируется.
- `approval.requested` эмитится до `run.terminal{awaiting_decision}`;
  `approval.resolved` эмитит worker на resume после полного решения batch'а,
  через тот же журнальный порт и под своим lease.
- `message.final.citations` прикрепляются только к непустому финальному ответу
  после owner-scoped проверки кандидатов ledger'а; `degraded` с непустым
  текстом citations сохраняет, пустой/пробельный ответ, ошибка и HITL-пауза
  citations не публикуют.

## Тесты

- `tests/unit/test_run_executor.py::test_stream_emits_tool_start_and_result` —
  пара start/result и отсутствие аргументов;
- `tests/unit/test_run_executor.py::test_stream_maps_tool_error_to_catalog_code` —
  `tool.error` с кодом каталога и без URL;
- `tests/contract/test_sync_subagents_disabled.py` — sync API/модули удалены,
  графы не содержат `task`/`task_*`, async-делегирование и pre-action review
  сохранены;
- `tests/unit/ui_reflex/test_projection_activity.py` — чтение legacy
  `delegation.*` старых журналов;
- `tests/unit/test_run_executor.py::test_stream_emits_reasoning_delta_from_content_blocks`,
  `tests/unit/infrastructure/test_projection_reasoning.py` — извлечение
  `reasoning.delta` из `content_blocks`, `reasoning_content` и `think`;
- `tests/unit/ui_reflex/test_projection.py::test_reasoning_delta_accumulates_and_collapses_on_answer` —
  накопление и авто-сворачивание блока рассуждений в проекции чата;
- `tests/unit/application/test_tool_events.py` — allowlist и санитизация
  payload;
- `tests/contract/test_event_payloads.py` — каждый `kind` есть в
  `PAYLOAD_TYPES`, а потребитель читает только объявленные поля своей схемы
  (AST-скан проекции и проверка на вымышленном ключе);
- `tests/unit/ui_reflex/test_projection_activity.py` — отображение строк
  действий и субагента;
- `tests/e2e/test_reflex_worker_acceptance.py::_assert_activity_block` —
  сквозной путь executor → журнал → UI для `tool.start/result` и `tool.error`;
- `tests/unit/application/test_worker.py::test_resume_emits_approval_resolved_with_decisions` —
  квитанция `approval.resolved` в журнале после полного решения batch'а;
- `tests/unit/ui_reflex/test_projection.py::test_approval_resolved_renders_receipt_and_clears_cards` —
  строка-квитанция в `ChatView.timeline`;
- `tests/unit/test_citation_ledger.py` — producer в executor (только успешные
  результаты `search_memory`, forged ToolMessage/non-JSON/лишние поля, граница
  хода по маркеру/`turn_prompt`, resume после хода без финального AI,
  HITL-resume без дублей и прошлых ходов, degraded) и `metadata.citations`
  текущей попытки worker'ом;
- `tests/unit/ui_reflex/test_projection_citations.py` — привязка citations к
  сообщению, восстановление из истории и wire-DTO;
- `tests/unit/ui_reflex/test_share_citations.py` — share-срез не раскрывает
  citations;
- `tests/contract/test_view_wire.py`, `tests/contract/test_citation_surface.py`
  — citations в view только при непустом списке и owner-scoped query на
  container-surface;
- `tests/integration/test_postgres_message_citations.py` — атомарная запись
  `metadata.citations` и owner-scoped детали на PostgreSQL.
