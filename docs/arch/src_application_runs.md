# Durable run core: порты, координатор, worker и жизненный цикл

> Слой `application`. Зависимости: стандартная библиотека и
> `src.application.events`. Хранилище: тестовые двойники (`tests/support/storage`) и
> PostgreSQL (`app.runs`/`app.run_events`/`app.run_inputs`/`app.run_metrics`).
> Composition root: `src/bootstrap/container.py` и
> `src/bootstrap/entrypoints/worker.py`.

Модули capability: `runs/dto.py`, `runs/ports.py`, `runs/coordinator.py`,
`runs/turn.py`, `runs/policy.py`, `runs/worker.py`, `runs/worker_execution.py`,
`runs/worker_context.py`, `runs/worker_finalize.py`, `runs/queries.py`,
`runs/lifecycle.py`, `runs/resume_payload.py`, `runs/compaction.py`. Общие
границы страниц живут кросс-capability в `shared/query_limits.py`;
фасады `dto/`, `ports/` и `use_cases/` удалены, импорт идёт напрямую по
capability-модулю.

## Зачем

Решения **D1/D2/Q4**: запуск переживает закрытую вкладку и рестарт UI-процесса.
Состояние запуска и поток событий durable **до** старта исполнения. `RunCoordinator`
— политика, порты — операции, UI видит только `EventEnvelope`.

```text
UI (worker-режим)                         worker (python -m src.bootstrap.entrypoints.worker)
  AcceptTurnUseCase                         tick():
    accept(run) ───────────┐                  claimable() → claim(lease)
    save_input(app.run_inputs)                  process(record)
                           ▼                      ├─ run_inputs → executor.stream
                  app.runs / app.run_inputs        │   или resume_payload → resume()
                           ▲                      ├─ heartbeat каждые lease/3
  follow_run(GetRunSnapshot, cursor) ◄────────────┤─ record(event) → app.run_events
    render(delta/final/…)                         └─ finalize(event+status) → app.*
```

В `worker`-режиме граф исполняет отдельный процесс. `inprocess` — не путь
исполнения, а метка деградации без PostgreSQL: ход отклоняется («требуются
PostgreSQL и worker»), и ни один запуск не исполняется в процессе UI.
Причина деградации видна UI отдельным полем снимка, поэтому он называет базу
или режим, а не только советует сменить режим. Смешивать режимы на одной БД
нельзя: UI в `inprocess` не ставит lease, и worker при reconcile вернёт такой
`running` в очередь на checkpoint-resume или пометит `interrupted` после лимита.

## `RunRecord`

| Поле | Смысл |
|---|---|
| `run_id` | Владелец последовательности `seq` |
| `conversation_id` / `thread_id` | Разговор пользователя и контекст графа |
| `user_id` / `agent_id` | Владелец и разрешённый сервером агент |
| `status` | `accepted → running → (awaiting_decision*) → completed/degraded/failed/cancelled/interrupted` |
| `idempotency_key` | Уникален в рамках `conversation_id`: повтор не создаёт второй run |
| `requested_model` / `requested_reasoning` | Что выбрал пользователь до резолва: `'auto'` для auto/best либо явные значения; не смешиваются с resolved `model`/`reasoning` |
| `gearshift_gear` | Активная ступень CognitiveGearshift на старте (`low`/`standard`/`high`); пусто — машина передач не активна (флаг выключен, не auto или fallback) |
| `attempt` | Инкремент при `claim`; вместе с `leased_by` образует fencing-пару |
| `resume_count` | Сколько checkpoint-resume попыток израсходовано; сбрасывается при `requeue` HITL |
| `leased_by` / `lease_expires_at` | Кто и до какого момента исполняет |
| `last_seq` | Последний сохранённый `seq` журнала |
| `resume_payload` | Решения HITL для `Command(resume=...)` либо маркер `checkpoint_resume` после обрыва worker'а |
| `cancel_requested_at` | Время запроса отмены |
| `required_credentials` | Несекретные имена ключей для resume (`llm:<provider>`, `mcp:<server>`); значения не хранятся |
| `error_code` / `error_message` | Типизированная ошибка `failed` |
| `trace_id` | 32-hex trace id accept-спана/финализации; resume не затирает сохранённый (`COALESCE`) |
| `trace_parent` | W3C traceparent accept-спана (`00-<32hex>-<16hex>-<2hex>`); worker передаёт его в `run_span_context` для дочерних спанов; resume/finalize не затирают сохранённый |
| `finished_at` | Момент терминального статуса |

`command_fingerprint` хранится в `app.runs`, но не входит в `RunRecord`: это
служебная колонка сверки ключа идемпотентности с содержимым команды.

`awaiting_decision` — не терминальный статус: lease снимается, запуск ждёт
решения. `degraded` — терминальный статус усечённого ответа.

## Требуемые ключи запуска (`required_credentials`)

`RequiredCredentialsResolver` (порт `RequiredCredentialsResolverPort`)
выводит имена каналов, которым на resume понадобится credential клиента:

- `llm:<provider>` — если серверный резолвер выбрал пользовательского
  провайдера с `requires_api_key`; серверный профиль стенда и локальный
  провайдер без ключа в список не входят. Признак `enabled` не учитывается:
  выбор уже разрешён, а выключенный провайдер — дефект настройки, не повод
  скрыть требование ключа;
- `mcp:<server_id>` — для `active`-сервера с хотя бы одним включённым
  инструментом, если функция MCP включена.

Список сортируется и дедуплицируется, значений ключей не содержит. Сбой одного
источника даёт WARNING и частичный результат: это метаданные для предупреждения
клиента, а не условие приёма, поэтому `AcceptTurnUseCase` дополнительно
оборачивает вызов fail-open. Имена пишутся в `app.runs.required_credentials`
той же транзакцией, что запуск и вход, и переживают терминальный статус.
`mcp:<server_id>` означает «запуск настроен использовать этот сервер», а не
«сервер точно требует токен»: конфигурация MCP не хранит обязательность.

Пространство имён не пересекается с `secret_refs`: ссылки запуска — непрозрачные
пары `(scope, binding_key)` вида `llm_provider/provider.<id>` и
`user_mcp/mcp.<id>`, а `required_credentials` — лишь имена-подсказки для клиента
и не дают доступа к секретам.

## Политика `RunCoordinator`

1. **`accept()`** идемпотентен по `(conversation_id, idempotency_key)`: повтор
   возвращает существующую запись, `AcceptTurnUseCase` не запускает граф и не
   дублирует ход. Запуск и его вход (`prompt` + непрозрачные `secret_refs`)
   пишутся **одной транзакцией**: worker не увидит claimable-запуск без
   сохранённого хода. Приём хода идёт через `TurnAcceptUnitOfWorkPort`:
   `app.conversations`, ход в `app.messages`, запуск и вход фиксируются вместе,
   поэтому сбой записи истории откатывает приём (`TurnAcceptWriteError`, повтор
   с тем же ключом безопасен). `AcceptTurnUseCase` и `StartForkedTurnUseCase`
   сами снимают ссылки `refs_for_user` владельца (`llm_provider`/`user_mcp`, без
   значений); повтор не перезаписывает `prompt` и дозаполняет `secret_refs`
   только если у `accepted`-запуска их ещё нет. Пустой `prompt` —
   терминальная валидация порта (в PostgreSQL дополнительно CHECK
   `length(prompt) > 0`). Внутри accept-спана (если UI-трейсинг включён)
   снимаются `trace_parent` и `trace_id` и сохраняются вместе с запуском;
   повтор возвращает уже сохранённые значения и не затирает их.
   **Auto/best и CognitiveGearshift:** `ResolveAgentSelectionUseCase` для
   `modes.model` в `{'auto','best'}` (trim/case-insensitive) проверяет обычный
   ACL агента, оставляет resolved-baseline provider (`AgentSpec.provider` или
   `default_provider`, `qwen3`→`ollama`) и модель `default_models[provider]`, а
   в `requested_model` пишет `'auto'`; обычный выбор пишет разрешённую модель в
   `requested_model`, нормализованный reasoning — в `requested_reasoning`
   (включая `'auto'`). Если запрошен auto-режим модели или effort и
   composition root передал `GearshiftResolverPort`, `AcceptTurnUseCase`/
   `StartForkedTurnUseCase` вызывают его с `run_id`, пользовательским prompt,
   baseline и requested-полями. Успех заменяет `provider`/`model`/`reasoning`
   resolved-выбором и пишет `gearshift_gear`; `requested_*` остаются
   пользовательскими. Любое исключение, невалидный ответ или `fallback=true`
   порта откатывает на baseline, сохраняя `requested_*` и `gearshift_gear=''`
   (fail-open, WARNING `gearshift_accept_fallback` без текста); `credentials`,
   `secret_refs` и запись запуска используют resolved provider/model, а
   `required_credentials` нормализуется. Fingerprint команды и
   `fork_command_fingerprint` не зависят от resolved-выбора. Явный
   `requested_reasoning != 'auto'` проверяется по capability resolved-модели до
   транзакции; auto-effort не валидируется (middleware мягко пропускает
   неподдерживаемый уровень). Структурные логи приёма/ветки содержат
   `gearshift_gear`/`gearshift_fallback`/`gearshift_reason` без prompt.
2. **Fingerprint команды.** При непустом `idempotency_key` вместе с запуском
   сохраняется `app.runs.command_fingerprint` — SHA-256 структурной части
   команды (разговор, `thread_id`, разрешённый агент, текст хода, `command`,
   `modes`, профиль). `secret_refs` в fingerprint не входят: это ссылки на
   секреты, а не идентичность команды. Тот же ключ с другим fingerprint отклоняется
   `IdempotencyConflictError` (409) без изменения запуска и входа.
3. **`claim()`** разрешён из `accepted` или при истёкшем lease; живой чужой
   lease → `None`.
4. **`heartbeat()`** — только владелец lease; `False` означает потерю запуска.
5. **`finish()`** — чужой lease или `attempt` → `NotFoundError`; терминальный
   переход снимает `steer_requested_at`, как и `finalize`. Идемпотентный повтор
   `transition` в тот же статус сверяет `attempt` и, пока lease установлен,
   `worker_id`; после терминала `leased_by` уже `NULL`, поэтому исходный
   владелец по схеме не восстанавливается (остаточный gap: повтор с тем же
   `attempt` и другим `worker_id` неотличим).
6. **`finalize()`** — атомарный финал: статус, `run.terminal` и удаление входа
   применяются одной операцией (`RunFinalizerPort`). В терминальной транзакции
   также удаляются транзитные `message.delta`: финальный текст уже в истории,
   а журнал остаётся транспортом. Там же закрывается остаток очереди сообщений
   (`app.run_messages: queued → cancelled`); если реализация финализатора этого
   не умеет (`cancels_pending_messages = False`), worker вызывает
   `cancel_pending` сам. На паузе `awaiting_decision` worker передаёт в
   `finalize` `resume_payload={'budget': {'usage', 'elapsed_sec'}}`; финализатор
   сливает его с существующим payload в той же транзакции
   (`COALESCE(resume_payload, '{}') || new`), поэтому сохранённые решения не
   теряются, а терминальный переход очищает payload. Отдельного
   `save_resume_budget` в `RunCoordinator`, порте и PostgreSQL-репозитории нет.
   При недоступности БД
   `PostgresRunFinalizer` отдаёт `RunFinalizeUnavailableError`; worker удерживает
   уже полученный результат и повторяет финал с backoff до 10 с, пока lease жив.
   In-memory сериализует их
   lock'ом, PostgreSQL — одной транзакцией `app.runs` + `app.run_events` +
   `app.run_inputs` + `app.run_metrics`. Чужой lease или `attempt` → `NotFoundError`
   без записи события. `RunMetrics` (usage/cost/degraded_reason/provider/model,
   queue_wait_ms, first_token_ms, tool_calls, tool_failures, claim_latency_ms,
   finalize_ms, checkpoint_ms, checkpoint_bytes) пишутся только для
   терминального статуса. Общий SQL upsert `app.run_metrics` —
   `src/infrastructure/persistence/runs/run_metrics_sql.py` (финализатор и
   reconcile-путь); `claim_latency_ms` замеряется в `RunCoordinator.claim`,
   `finalize_ms` — в финализаторе, `checkpoint_bytes` — в терминальной
   транзакции; `checkpoint_ms` пока не измеряется (`NULL`). После фиксации
   терминального статуса worker просит слой трейсинга дожать буфер спанов
   запуска: хук вызывается без ожидания экспорта, поэтому сеть коллектора не
   задерживает финал, а его сбой не меняет статус.
7. **`reconcile_stale()`** — `running` с истёкшим lease: если `resume_count`
   меньше лимита и нет отмены, запуск возвращается в `accepted` с маркером
   `checkpoint_resume`, счётчик увеличивается, а существующие `decisions` и вход
   (`app.run_inputs` с `prompt`, `secret_refs`) сохраняются. После лимита —
   `interrupted(lease_expired)`, и вход удаляется. Залипший `accepted` без входа
   и маркера старше 5 минут →
   `failed(input_missing)`. Терминальные переходы reconcile пишут
   `run.terminal` и `app.run_metrics` в той же транзакции, что и смену статуса.
8. **`claimable()`** — только `accepted` с входом или `resume_payload` (HITL или
   checkpoint-resume); порядок приоритета описан в разделе «Worker».
   Второй активный run в разговоре отклоняется `BusyError` (Q1). Если у
   пользователя уже `max_active_runs_per_user` запусков в `running`, его
   следующие запуски остаются в `accepted` и ждут слота; `max_pending` не
   ограничен.
9. **`save_input()` / `input_for()` / `drop_input()`** — входной ход (PII) и
   `secret_refs` в отдельной таблице; удаляются после терминального статуса.
   Новый запуск получает вход атомарно через `accept_with_input`; `save_input`
   остаётся для совместимых путей. Ссылки не содержат значений и не попадают в
   события, логи и чекпоинт; worker читает их при старте/resume и разрешает
   значения через `UserSecretsService.resolve_ref` только на egress-границе.
10. **`requeue()`** — `awaiting_decision → accepted` с `resume_payload`;
    сбрасывает `resume_count` и снимает устаревший маркер `checkpoint_resume`,
    чтобы продолжение снова шло через решения HITL. `app.run_inputs` не меняет:
    снимок `secret_refs` остаётся до терминала, worker повторно разрешает его на
    resume с проверкой владельца, отзыва и `allowed_hosts`.
11. **`request_cancel()`** — durable-флаг; исполнитель останавливается
    кооперативно и фиксирует `cancelled`.
12. **`record()`** — семантические события. `message.delta` по умолчанию не
    пишется (восстанавливается из `message.final`); worker контейнер включает
    `persist_deltas=True` и батчирует дельты. Порт журнала
    `RunEventStorePort.append(..., lease=..., now=...)` сам обновляет
    `app.runs.last_seq` и `updated_at` (при переданном `now`) в той же
    транзакции; `RunCoordinator.record` передаёт `now` и не делает второй
    `touch_last_seq`. Метод порта `touch_last_seq` остаётся для явных прямых
    обновлений курсора, но не дублирует путь записи событий.

## Worker: протокол одного запуска

1. `claimable(limit, max_active_per_user, max_running_subagent, background_age_boost_after_sec, max_background_candidates, prefer_foreground)` — только `accepted` с входом/resume; порядок: resume (`resume_payload IS NOT NULL`) → aged `subagent` (ожидание дольше порога, в пределах фоновой квоты) → `interactive`/`subagent_followup` → остальные классы → не-aged `subagent`; внутри приоритета `created_at, run_id`. Пользовательский лимит считает только `running` не-фоновые запуски, фон ограничен глобальной квотой `max_running_subagent` и числом фоновых кандидатов worker'а; `prefer_foreground` скрывает фон, пока есть интерактивный кандидат (контракт одного слота).
2. `claim(run_id, worker_id, max_active_per_user, max_running_subagent)` — атомарный `UPDATE ... RETURNING`; чужой живой lease не отбирается. Квота проверяется здесь же под транзакционной advisory-блокировкой: `user_id` для не-фонового лимита и общий ключ `run-claim:subagent-quota` для глобальной фоновой квоты.
3. `run_forever` держит набор активных задач и забирает следующий запуск, пока
   есть свободный слот (`max_concurrent_runs`); один долгий запуск не блокирует
   остальные слоты. `tick()` — однопроходный вариант для тестов и скриптов.
4. `process(record)`:
   - `run.accepted` пишет worker, а не UI (нет двух писателей в один `seq`);
   - heartbeat продлевает lease; потеря lease останавливает чтение потока, и
     запуск не получает фиктивный терминальный статус. Один порт
     `heartbeat_status` возвращает `RunHeartbeatStatus` (`alive`, `user_deleted`,
     `cancel_requested`, `steer_requested`): PostgreSQL делает один
     `UPDATE ... RETURNING` с проверкой `leased_by`/`status`/`attempt` и
     `EXISTS app.deleted_users`, поэтому тик не читает tombstone и флаги
     отдельными запросами. Если наследник `RunCoordinator` переопределил
     `heartbeat`, флаги читаются отдельными портовыми методами;
   - по `checkpoint_resume` worker продолжает граф через `astream(None)`, не
     добавляя новый пользовательский ход;
   - запись события, heartbeat, смена статуса (`transition`/`finish`) и финал
     проверяют `attempt` вместе с `leased_by`: после перехвата протухшая
     попытка не дописывает журнал и не меняет статус. Исключение — идемпотентный
     повтор `transition` в тот же терминальный статус: он сверяет `attempt`, а
     `worker_id` — только пока lease ещё установлен;
   - если heartbeat падает дольше `lease_seconds`, worker считает lease
     потерянным и прекращает чтение (reconcile другого процесса уже мог
     вернуть run в очередь или пометить `interrupted`);
   - `message.delta` батчируется по порогу символов или по интервалу
     (`SISYPHUS_WORKER_DELTA_FLUSH_MS`, по умолчанию 100 мс), поэтому пауза
     модели не оставляет текст невидимым; порядок `дельта → tool.start`
     сохраняется, `seq` назначается одной задачей;
   - чтение следующего события конкурирует с ожиданием
     `cancel`/`lease-loss`/`shutdown`: молчащий stream останавливается, не
     дожидаясь следующего события;
   - при внешней отмене `process()` насос потока отменяется и ожидается,
     поэтому runtime-поток не переживает владельца;
   - весь поток читается **одной** задачей-насосом, а события передаются через
     очередь: `trace_context` привязывает и снимает атрибуты OpenTelemetry, и
     токен контекста нельзя снимать из чужой задачи. Чтение по одному `anext`
     в отдельных задачах роняло HITL-resume (`Token was created in a different
     Context` около `Failed to detach context`);
   - `run.terminal` фиксируется атомарно со статусом и удалением входа
     (`finalize()`), поэтому «событие есть, статус отстал» невозможно.
5. `awaiting_decision` — worker отпускает запуск, lease снят.
6. `SIGTERM`/`stop` — новые claim прекращаются, активные получают
   `drain_timeout`; затем чтение закрывается, но run **не** помечается
   `cancelled` — он остаётся `running`; reconcile вернёт его в очередь на
   checkpoint-resume (пока не исчерпан лимит попыток) или в `interrupted`.

## Resume после обрыва worker'а

`reconcile_stale()` не сразу закрывает просроченный `running`: пока
`resume_count` меньше `CHECKPOINT_RESUME_LIMIT`, запуск возвращается в
`accepted` с `resume_payload={"checkpoint_resume": true}`. Worker вызывает
`astream(None, config)` — LangGraph продолжает с последнего checkpoint, не
дублируя пользовательский ход. После лимита запуск становится
`interrupted(lease_expired)`. На resume worker передаёт исходный prompt входа
(`app.run_inputs.prompt`) как `turn_prompt` в `RunRequest`/`ResumeRequest`, а
при отсутствии входа границу текущего хода дополнительно держит серверный
маркер стартового `HumanMessage` в checkpoint (`sisyphus:turn:<run_id>`).
Steer сохраняет тот же маркер и `turn_prompt`, поэтому citations и
tool-события не смешиваются с прошлыми ходами и попытками
([citations](./src_application_citations.md)).

`resume_count` не совпадает с `attempt`: `attempt` инкрементируется каждым
`claim`, поэтому после HITL-паузы он уже больше единицы. Счётчик растёт только
в reconcile, а `requeue` сбрасывает его, давая HITL-сегменту собственную одну
попытку восстановления. Решения HITL при этом не стираются: reconcile
дописывает маркер к существующему `resume_payload`, а новый `requeue` снимает
устаревший маркер, чтобы следующее продолжение снова шло через решения.

## Resume после решения HITL

`ResolveApprovalUseCase` фиксирует решение и идемпотентно применяет действие
(`proposal:<id>`). `ResumeRunUseCase` вызывает `requeue()`: решения сохраняются
в `resume_payload` (reject несёт `message` из комментария), worker подхватывает
запуск, строго проверяет структуру payload (`resume_payload.py`) и вызывает
`resume()`; повреждённый payload закрывается `failed(runtime_contract)` до
вызова исполнителя. Прямого исполнения графа в процессе UI нет.

Это переживает рестарт и UI, и worker'а. `resume_payload` очищается терминальным
переходом. При падении worker'а уже после claim с решениями reconcile делает
одну checkpoint-resume попытку: решения остаются в payload, а продолжение идёт
с последнего checkpoint; если граф снова встал на interrupt, решения можно
подтвердить повторно. На паузе worker передаёт в `finalize` (`RunFinalizerPort`)
`resume_payload` с `budget` (`usage`, `elapsed_sec`), и финализатор сливает его
с существующим payload в той же транзакции, не стирая решения; `requeue` сливает
новые решения с существующим payload. Бюджет считается по сумме сегментов, а не
начинается заново после каждой паузы. Отдельного метода `save_resume_budget` в
координаторе, порте и PostgreSQL-репозитории нет.
Подробности HITL — [src_application_hitl](./src_application_hitl.md).

## AdaptiveAutonomy после паузы HITL

`WorkerFinalizeMixin._finish` после успешной фиксации `awaiting_decision`
(`finalized=true`) вызывает необязательный `AutonomyHitlService.resolve_after_pause`
из `application/autonomy/hitl.py`; сбой хука пишется `WARNING` и не меняет
статус. Сервис не читает ничего и не вызывает классификатор, если гейт не
собран (фича выключена), режим пользователя `manual` или запуск уже не
`awaiting_decision`. Для pending-предложений применяется детерминированная
политика P0 (`application/autonomy/policy.py`): P0 (`propose_support_issue`,
destructive/неизвестные MCP, `execute`, неизвестные виды) остаётся человеку
без вызова классификатора; non-P0 (MCP read/write в разрешённом режиме)
спрашивает `AdaptiveAutonomyGate` и при `silent_execute` записывает решение
через `ResolveApprovalUseCase.execute_autonomy`. Ошибки записи логируются
`WARNING` и оставляют карточку пользователю. Если после прохода в запуске не
осталось pending-предложений и последний batch решён полностью, сервис вызывает
`RunCoordinator.requeue` с решениями в порядке `action_index` (лог
`autonomy_requeued`); частичный batch не возобновляется (`autonomy_partial`),
запуск остаётся `awaiting_decision`. Повторный вызов идемпотентен: решения уже
записаны, `requeue` допустим только из `awaiting_decision`.
`cancel_pending`/`expire_pending_by_run` выполняются только для терминального
статуса, поэтому пауза не теряет proposals до авто-резолва.
`GetUserSpendSummaryQuery` (`application/spend/queries.py`) отдаёт владельцу
справочную сводку по `app.run_metrics` за сегодня (UTC) и 30 дней;
`SpendLimitsConfig` остаётся декларацией без enforcement.

## Сообщения внутри активного запуска

Пока запуск входит в публичный набор `QUEUEABLE_RUN_STATUSES`
(`running`/`awaiting_decision` из `application/runs/queue.py`; совместимый алиас
`_QUEUEABLE_STATUSES` оставлен для UI-адаптера), пользователь дописывает
сообщения: `EnqueueRunMessageUseCase` кладёт строку в `app.run_messages` (до трёх
на запуск) и ход в историю с тем же `message_id`, поэтому сообщение видно
сразу. Постановка сообщения и запись истории — одна операция порта
(`record_history` получает транзакционно-связанный репозиторий разговоров), а не
две независимые записи: сбой истории откатывает и строку очереди. В PostgreSQL
advisory-lock берётся в порядке `run_id` → `user_id` (как у финала), затем
существующий `idempotency_key` проверяется до статуса и лимита: повтор
возвращает сохранённое сообщение даже при полной очереди или закрытом запуске,
тот же ключ с другим текстом (fingerprint нормализованного текста) даёт
`IdempotencyConflictError`, повтор после redaction — `InvalidCommandError`; затем
статус читается `FOR SHARE`, проверяется число `queued` и вставляется строка.
Дальше есть два пути доставки:

- **без остановки** — middleware доставки на каждом вызове модели (в том числе
  у субагента) добавляет `HumanMessage` в `ModelRequest` и возвращает
  `Command(update={'messages': ...})`, поэтому сообщение фиксируется в
  checkpoint через `add_messages`; повтор не дублирует его по `message_id`;
- **«отправить сейчас»** — `steer_requested_at` в `app.runs`, worker замечает
  флаг на heartbeat, прекращает читать поток на безопасной границе (активный
  инструмент не прерывается), вливает очередь через `aupdate_state`, снимает
  флаг со своим `lease` (чужая или протухшая попытка флаг не снимает), пишет
  `run.status{steering: true}` и продолжает `astream(None)` в том же
  запуске и `attempt`. Способность объявляет `RunSteeringPort`; исполнитель
  без неё ход не прерывает, и доставку выполняет только middleware. Сегментов
  не больше `MAX_STEER_SEGMENTS`; после лимита
  запуск завершается `failed(steer_limit)`, чтобы прерывания не шли циклом.

На HITL-resume флаг обрабатывается только после первого события графа: до него
`Command(resume=...)` ещё не применён, и остановка вернула бы ту же карточку
подтверждения. Очередь при этом не теряется — middleware доставит её на
ближайшем вызове модели в любом случае. Терминальный переход снимает флаг той же
транзакцией, что и статус: просьба, пришедшая вместе с финалом, не остаётся в
записи завершённого запуска.

Терминальный финал отменяет остаток очереди: `queued` → `cancelled` в той же
транзакции, что статус (или вызовом `cancel_pending` от worker'а, если
финализатор этим не владеет). Строка не удаляется: пользователь видит, что
сообщение принято, но не доставлено, а блок «ждут доставки» у завершённого
запуска не появляется. Reconcile для `interrupted`/`failed(input_missing)`
закрывает запуск мимо финализатора, поэтому снимает остаток сам.

## SmartSteerTriage: предложение отдельной ветки

`TriageActiveRunMessageUseCase` (`application/runs/steer_triage.py`) заменяет
прямую постановку сообщения в очередь на входе `POST /runs/{id}/messages` и в
UI-композере. Сначала проверяются владелец, текст и повтор
`idempotency_key`: существующее pending-предложение возвращает ту же карточку,
существующее сообщение очереди — тот же `message_id` без вызова
классификатора; тот же ключ с другим текстом — `IdempotencyConflictError`.
Для активного (`running`/`awaiting_decision`) запуска классификатор
(`SmartSteerTriageClassifier`) получает только запрос запуска и новое
сообщение. При выключенном флаге/классификаторе, достигнутом лимите pending
(`DECISION_MODELS_STEER_TRIAGE_MAX_SIDE_BRANCH_PER_RUN`), любом сбое, низкой
уверенности или невалидном ответе вызывается прежний
`EnqueueRunMessageUseCase` (`kind='queued'`). `SIDE_BRANCH` только создаёт
pending-предложение в `app.steer_branch_proposals` (`kind='side_branch_proposed'`)
— ни очередь, ни история сообщений не меняются, ветка автоматически не
запускается; сбой записи предложения возвращает сообщение в очередь, чтобы не
потерять ввод.

`ListSteerProposalsQuery` отдаёт владельцу только pending-карточки активного
запуска (join `app.runs` по `running`/`awaiting_decision`), с безопасным
`preview` без полного текста; чужой/неизвестный запуск — единый
`NotFoundError`. `ResolveSteerProposalUseCase` принимает явное действие
владельца `accept_branch` / `enqueue_now` / `dismiss` по pending-предложению:
- `accept_branch` создаёт новый разговор с детерминированным `uuid5` от
  `proposal_id` и durable-запуск первым ходом (`AcceptTurnUseCase`, агент из
  исходного запуска, ключ `steer-proposal:<id>`) и не трогает исходный запуск
  даже во время исполнения; CAS `pending → accepted` записывает
  `resolved_conversation_id`/`resolved_run_id`;
- `enqueue_now` требует активный исходный запуск (`proposal_stale` для
  терминального) и ставит текст в очередь с ключом `steer-proposal:<id>`, затем
  CAS `pending → enqueued` с `resolved_message_id`;
- `dismiss` — CAS `pending → dismissed`; повтор `dismiss` идемпотентен.
Успешный переход очищает `content` и ставит `decided_at`; повтор
`accept_branch`/`enqueue_now` возвращает сохранённые идентификаторы
идемпотентно, несовместимое действие — `InvalidCommandError`
(`steer_proposal_resolved`). Чужое/неизвестное предложение неотличимо
(`NotFoundError`) и не меняет БД. HTTP-граница отвечает `202` с
`{ok: true, kind: 'side_branch_proposed', proposal: {proposal_id, preview,
created_at}}` без `message_id`; обычный путь добавляет `kind: 'queued'`.
`RunMessageQueuePort.find_by_idempotency` до классификатора возвращает уже
поставленное сообщение, а после redaction отклоняет повтор
`InvalidCommandError(message_redacted)`.

## Переписывание последней реплики (`StartForkedTurnUseCase`, `rewrite_last`)

`StartForkedTurnCommand.rewrite_last=True` использует тот же
`StartForkedTurnUseCase`, транзакцию приёма и механизм ветки-разговора
(`thread_id == conversation_id` не меняется, таблиц и событий не добавляется).
Статус исходного запуска читается через транзакционно-связанный
`TurnAcceptRunsPort.get_run` на соединении приёма (без второго соединения пула
и без чтения вне транзакции). Перед чтением снимка rewrite берёт
`lock_conversation_for_accept(user_id=..., conversation_id=...)` — тот же
transaction-level advisory-lock и тот же порядок `user_id` → `conversation_id`,
что у `accept_with_input`. Сначала проверяются существование и владелец
источника, затем под локом источник и сообщения перечитываются, поэтому
конкурентный обычный ход в тот же разговор либо успевает до lock (и rewrite
видит новую последнюю реплику → `VersionConflictError`), либо ждёт коммита
rewrite. Форма команды и длина `prompt` (`MAX_TURN_PROMPT_CHARS`) проверяются
в `_validate` до открытия транзакции и взятия лока. Внутри транзакции приёма
под локом до создания записей проверяются:

- последняя реплика пользователя по `list_messages(source_conversation_id,
  limit=2)`: сообщения после неё допустимы только как `assistant` того же
  `run_id`, иначе `InvalidCommandError(rewrite_not_last)`;
- `last_user.run_id == command.source_run_id`, иначе
  `VersionConflictError` (`rewrite_stale_target`);
- `list_user_messages_for_run(last_user.run_id)` содержит ровно одну реплику,
  иначе `InvalidCommandError(rewrite_ambiguous)` (очередь не даёт однозначной
  цели);
- запуск существует у владельца в этом разговоре (`NotFoundError`), его
  статус не `accepted`/`running`/`awaiting_decision` (иначе `BusyError`);
  терминальные статусы допустимы;
- новый `prompt.strip()` отличается от старого текста (`rewrite_unchanged`).

Контекст ветки — `list_messages_up_to(source_conversation_id, max_seq=
last_user.seq - 1)` + `normalize_fork_context`; `source_excerpt` сжимает старый
текст пользователя (≤280 символов), `source_title` — заголовок источника.
Повтор с тем же `idempotency_key` возвращает существующую ветку после сверки
fingerprint; `fork_command_fingerprint` добавляет `rewrite_last=True` в
canonical JSON только для этого режима (fingerprint обычного fork совпадает с
прежним контрактом), поэтому обычный fork и rewrite с одним ключом конфликтуют
(`IdempotencyConflictError`).

## SpeculativeFork: группы ветвления и reverse-арбитраж

`src/application/speculative_fork/` содержит DTO/порты и сценарии фичи:
`ForkAdvisorService` вызывается worker'ом после успешной фиксации `completed`
обычного интерактивного хода (не для research/scheduled/
speculative_fork, failed/degraded/cancelled и коротких ответов) и создаёт
durable-группу `app.fork_groups` (`proposal` — без запуска run; `speculative` —
две read-only ветки). `StartSpeculativeForkUseCase` в одной транзакции на ветку
создаёт `app.conversations`, сообщение пользователя, `app.conversation_forks`
(контекст до последнего пользовательского запроса), запуск/вход
(`execution_class='speculative_fork'`, `agent_id='speculative_fork_assistant'`,
`idempotency_key='fork-group:<group_id>:<idx>'`) и строку
`app.fork_group_branches`; сбой откатывает ветку целиком, а недобор двух веток
помечает группу `failed(branch_start_failed)`. `ForkAdjudicatorService`
вызывается на терминальном статусе запуска ветки, ждёт терминала обеих,
делает CAS `running -> adjudicating` и выбирает победителя/ничью/ошибку по
reverse-проверке; ошибка классификатора оставляет группу `failed` без
победителя. Оба хука внедряются в `RunWorker` опционально (`None` при
выключенном decision models/fork advisor) и вызываются после фиксации
терминала в `try/except` с WARNING, не меняя статус и историю. Запросы
`ListForkGroupsQuery`/`GetForkGroupQuery` и действия
`ResolveForkProposalUseCase`/`AdoptSpeculativeBranchUseCase` owner-scoped;
чужой/неизвестный id даёт единый `NotFoundError`. `ListRunsQuery.list_for_user`
исключает `execution_class='speculative_fork'`, а кураторы памяти/скиллов и
триггеры — такие completed-запуски из своих выборок; скрытые `research`/
`subagent` и системные `subagent_followup` исключаются из списка запусков и
триггеров тем же единым набором констант (`application/conversations/visibility.py`).

## Отмена, Q1 и TTL

`CancelRunUseCase` принимает только `run_id`; владелец проверяется по principal.

| Статус | Поведение |
|---|---|
| `accepted` / `awaiting_decision` | Исполнения нет: proposals → `expired`, `run.terminal{cancelled}`, вход удаляется |
| `running` | Durable `cancel_requested_at`; worker/UI останавливаются кооперативно |
| терминальный | Идемпотентный ответ, новых событий нет |

Кооперативность: worker проверяет флаг в heartbeat (раз в `lease/3`). Чтение
потока ждёт события остановки конкурентно, поэтому молчащий stream не
задерживает отмену до следующего токена. Жёстко убивать поток нельзя: LangGraph
и checkpointer должны закрыться штатно.

**Q1:** частичный уникальный индекс `runs_conversation_active_uniq` по
`conversation_id` для `accepted/running/awaiting_decision`. Второй submit
получает `BusyError` (409), инвариант держит БД. Миграция чинит исторические
дубли: оставляет самый новый активный run, остальные → `interrupted(superseded)`.

**TTL proposals** (`ExpireStaleProposalsUseCase`):

1. `pending`-proposal запуска в терминальном статусе → `expired`;
2. `pending` старше TTL (24 ч, `SISYPHUS_APPROVAL_TTL_HOURS`) → `expired`,
   зависший `awaiting_decision` → `failed(approval_expired)` и снятие Q1-слота.

Проход батчевый: запуски пачки читаются `get_many` (`SELECT ... WHERE run_id =
ANY`), proposals гасятся `BatchProposalRepositoryPort.expire_pending_many`,
а проверка «есть ли ещё pending» для `awaiting_decision` идёт через
`list_run_ids_with_pending`; узкие двойники без пакетных методов проходят тот
же сценарий поэлементным fallback'ом. Вызывается при старте
(`ensure_runtime_ready`) и периодически worker'ом; ошибки политики не блокируют
чат.

## Отказы worker'а

| Ситуация | Поведение |
|---|---|
| Нет входа у claimable | `failed(input_missing)` |
| Поток без `run.terminal` | `failed(runtime_contract)` |
| Исключение исполнителя | `failed` с типизированным `code` |
| Потеря lease | Обработка стоп, статус не подменяется; reconcile вернёт в очередь на checkpoint-resume или в `interrupted` после лимита |
| Heartbeat недоступен дольше lease | Чтение и side effects останавливаются; run остаётся `running` → reconcile: checkpoint-resume или `interrupted` |
| SIGTERM во время stream | `stop` закрывает чтение, run не финализируется → reconcile: checkpoint-resume или `interrupted` |
| Внешняя отмена `process()` | Насос потока отменяется и ожидается; run остаётся `running` |
| Падение worker'а | Lease истекает → reconcile: одна попытка checkpoint-resume (вход и `secret_refs` сохраняются), затем `interrupted` с удалением входа |
| Решение HITL после рестарта | proposal/decision и снимок `secret_refs` durable; `requeue` → resume без повторного ввода ключа. Worker заново разрешает ссылки из Secret Vault с проверкой владельца/отзыва/`allowed_hosts`; отозванный или недоступный секрет даёт типизированный отказ без сети |
| Модель недоступна на старте | Worker логирует resolved-профиль, пишет `WARNING` и продолжает работу; ошибка провайдера фиксируется в run как `failed(provider_unavailable)` |

В PostgreSQL история (`app.conversations`/`app.messages`) пишется **той же
транзакцией**, что terminal event, статус, метрики и удаление входа: `final_reply`
передаётся в `RunFinalizerPort.finalize`. In-memory финализатор не умеет
атомарную запись, поэтому worker пишет историю отдельно и при её сбое понижает
`completed` до `degraded(history_write_failed)`. Повтор ответа дедуплицируется по
`(run_id, role)`. `metadata.citations` собирается из последнего `message.final`
текущей попытки/потока (не сканированием журнала и не из прошлых attempts);
сбой разбора citations опускает их, не теряя ответ, повторная финализация
идемпотентна.

## Идентификаторы и права

- `run_id` — не `client_token`: вкладка не владеет запуском.
- `user_id` берётся из проверенного principal, не из payload.
- `worker_id` — `host:pid` или `SISYPHUS_WORKER_ID`.

## Схема БД

`db/migrations/010_runs/010_durable_runs.sql` + `030_worker_inputs.sql` +
`040_runs_lifecycle/010_run_lifecycle.sql` + `040_run_secrets.sql` +
`140_runs/010_run_command_fingerprint.sql` +
`190_runs_resume_count/010_run_resume_count.sql` +
`260_run_trace_id/010_run_trace_id.sql` +
`300_run_trace_parent/010_run_trace_parent.sql` +
`343_run_input_secret_refs/010_run_input_secret_refs.sql` +
`351_gearshift/010_gearshift.sql` +
`353_fork_groups/010_fork_groups.sql` +
`355_message_metadata/010_message_metadata.sql`:

- `app.runs` — статус/lease/idempotency, `command_fingerprint`, `resume_count`,
  CHECK на статусы, `last_seq >= -1`, nullable `trace_id` (32 hex) и
  `trace_parent` (W3C `00-<32hex>-<16hex>-<2hex>`); оба trace-поля обновляются
  через `COALESCE`, чтобы resume/finalize не затирали сохранённое;
- `requested_model`/`requested_reasoning` (TEXT NOT NULL DEFAULT `''`, backfill
  из `model`/`reasoning` существующих строк) и `gearshift_gear` (TEXT NOT NULL
  DEFAULT `''`, CHECK `''|low|standard|high`, имя
  `runs_gearshift_gear_check`); `RunRecord` и `RunRequest` несут те же поля, а
  `ResumeRequest`/executor пробрасывают их в configurable resume;
- уникальный `(conversation_id, idempotency_key)`; частичный Q1-индекс;
- `cancel_requested_at`; индекс `(status, lease_expires_at)`;
- `app.run_events (run_id, seq)` PK + уникальный `event_id`; append и terminal
  finalize берут `app.runs` под `FOR UPDATE` и при занятом `seq` сдвигают событие
  на следующий номер, поэтому отмена и worker не теряют событие;
- `app.run_inputs (run_id PK → app.runs ON DELETE CASCADE, prompt, secret_refs JSONB)`:
  миграция `343_run_input_secret_refs` заменяет legacy `secrets` на
  `secret_refs` (массив `{secret_id, scope, binding_key}` без значений, CHECK
  `jsonb_typeof = 'array'`); сырых секретов в таблице нет;
- `resume_payload JSONB`;
- `app.steer_branch_proposals` (`350_smart_steer_triage`): `proposal_id UUID PK`,
  `user_id`/`conversation_id`/`run_id` с FK-каскадом, `idempotency_key` UNIQUE на
  `run_id`, `status ∈ {pending, accepted, enqueued, dismissed, expired}`,
  `content` (до решения; после CAS-решения очищается CHECK'ом),
  `content_fingerprint`, `resolved_*` и `decided_at`; индексы по
  `(user_id, conversation_id, status, created_at DESC)`, `(run_id, status)` и
  частичный pending-индекс;
- `db/migrations/271_run_status_indexes/010_run_status_indexes.sql` —
  частичные индексы фоновых sweep'ов: `proposals_pending_created_idx`
  (`app.proposals(created_at) WHERE status='pending'`),
  `proposals_pending_run_idx` (`(run_id) WHERE status='pending'`),
  `runs_awaiting_updated_idx` (`app.runs(updated_at)
  WHERE status='awaiting_decision'`); TTL/reconcile не сканируют терминальный
  хвост таблиц;
- `db/migrations/272_run_metrics_timing/010_run_metrics_timing.sql` —
  `app.run_metrics.claim_latency_ms`/`finalize_ms` (BIGINT NOT NULL DEFAULT 0)
  и nullable `checkpoint_ms`/`checkpoint_bytes` с CHECK ≥ 0;
- `app.run_metrics` — usage/cost/degraded_reason/wall clock, ожидание в очереди,
  первый токен, число tool-вызовов/сбоев, claim/finalize latency и объём
  checkpoint-треда завершённых run'ов;
- `app.run_cost_by_status` — агрегат по `agent/provider/model/status`;
- `app.run_cost_per_accepted` — весь расход / число `completed`; `degraded`,
  `failed`, `cancelled`, `interrupted` видны отдельно и не считаются accepted;
- `353_fork_groups` расширяет CHECK `execution_class` значением
  `speculative_fork` и создаёт `app.fork_groups`/`app.fork_group_branches` для
  групп ветвления и двух read-only веток.

Файлы применяются сортировкой путей (`db/migrations/*/*.sql`); раскладку
проверяют `make db-verify` и `test_db_inventory.py`. Retention журнала —
`maintenance.purge_terminal_run_events(INTERVAL '30 days')`; текст ответа к
этому моменту уже в `app.messages`.

## Чтение для UI (`GetRunSnapshotQuery`)

`GetConversationRunQuery` — точка восстановления экрана чата после reload. Он
сначала ищет активный run разговора (`find_active_by_conversation`) и отдаёт его
журнал; если активного нет, возвращает последний run разговора
(`find_latest_by_conversation`) вместе с его `run.terminal`
(`find_last(run_id, kind)`). Статус лежит в `app.runs`, а причина исхода
(`error.message`, `degraded_reason`) — только в payload события, поэтому без
второго чтения после перезагрузки терялись бы и статус, и причина.

`GetActiveRunQuery` остаётся отдельным запросом «есть ли активный run»: по нему
клиент решает, продолжать чтение журнала или показать терминальный исход.

- запуск и страница событий приходят одним `get_run_snapshot`
  (`LEFT JOIN LATERAL` + `LIMIT` по событиям): снимок согласован MVCC и не
  делает второй round-trip на каждый тик polling'а;
- `events` — страница (`limit` 1..1000) с `seq > after_seq`;
- курсор продолжения — `RunCoordinator.last_seq()` (MAX(seq)), а не
  `app.runs.last_seq`, который может отставать;
- `next_seq` — курсор последнего включённого события (равен `after_seq`, если
  новых нет);
- неизвестный запуск → `NotFoundError`, плохая пагинация → `InvalidCommandError`.

`ListRunsQuery` и `GetRunQuery` — чтение списка и одного запуска для `GET /runs`
и `GET /runs/{id}`. `GetRunQuery` возвращает только запуск владельца: чужой и
неизвестный `run_id` дают единый `NotFoundError`, чтобы API не раскрывало
существование чужого запуска. Wire-поля run (`RunDto`) — allow-list без
`thread_id`, `user_id`, `resume_payload`, lease/attempt и `idempotency_key`;
`required_credentials` отдаётся как список имён ключей. Состояние и снимок
разговора (включая ссылки `active_run`/`latest_run`) описаны в
[src_application_conversations](src_application_conversations.md).

## Read-модели workspace

`ListRunsQuery` (`list_for_user`) и `ListPendingProposalsQuery`
(`list_pending_for_user`) отдают только объекты проверенного principal'а и
ограничены страницей `MAX_WORKSPACE_PAGE`. Это read-модели для «Сегодня» и
«Истории»; журнал событий они не читают. Запуски с `execution_class='research'`,
`'speculative_fork'`, `'subagent'` и `'subagent_followup'` исключены из
`list_for_user`: карточки research и subagent живут в отдельных запросах, а
спекулятивные ветки скрыты до `adopted_at`.

Терминальные реакции подсистем собраны в `CompositeRunTerminalHook`
(`runs/terminal_hooks.py`): каждый хук (`GoalProgressService`,
`ResearchProgressService`, `SubagentTaskProgressService`) вызывается независимо,
ошибка одного логируется и не отменяет остальные и уже зафиксированный финал.
Куратор памяти читает только `completed`-run'ы обычных `chat`-разговоров:
`execution_class='research'`, `'speculative_fork'`, `'subagent'` и
удалённые/скрытые разговоры исключены из его выборки (`list_runs_for_curation`,
`list_due_users`), а служебный вход `subagent_followup` не попадает в сообщения
куратора; финальный ответ продолжения остаётся допустимым.

`GetRunResumePlanQuery` восстанавливает безопасное продолжение после сбоя
между записью решений и `resume`: для `awaiting_decision` собирает решения
последнего непустого batch'а в порядке `action_index`. Legacy-batch с пустым
`batch_id` автоматически не возобновляется; незавершённый batch даёт `None`.
Повторное применение правок не выполняется — только `RunCoordinator.requeue`.
`execute_many(run_ids=..., actor_user_id=...)` возвращает планы по набору
запусков одним `get_many`, `ProposalRepositoryPort.list_by_runs` и
`get_decisions` (история не делает N+1); неизвестные/чужие/не ожидающие
решения пропускаются.

`ListRunsQuery` пересоздаётся в `AppContainer._bind_run_storage` после замены
in-memory репозитория на PostgreSQL. Прокси `Proposals` сохраняет ссылку и
пересборки не требует.

## Ссылки на read-only разговор

`CreateConversationShareUseCase` проверяет владельца, фиксирует
`snapshot_seq = last_message_seq(conversation_id)`, ставит `expires_at = now + 24h`
и возвращает сырой токен; `ConversationShareStorePort` получает только SHA-256.
`ExtendConversationShareUseCase` продлевает конкретную ссылку на 24 часа от
текущего момента, `ListConversationSharesQuery` отдаёт состояние ссылок для
панели, `RevokeConversationSharesUseCase` отзывает их. `GetSharedConversationQuery`
принимает только токен: ссылка — capability, поэтому аутентифицированный зритель
не требуется и сессия не проверяется. Запрос проверяет окно доступа и читает
сообщения до среза.

Отказ единый для неизвестной, отозванной и удалённой ссылки
(`NotFoundError('Ссылка недоступна.')`): по ответу нельзя определить, существовал
ли разговор. Истёкшая ссылка отвечает `NotFoundError('Ссылка недействительна.')`:
токен уже был у получателя, отдельный текст не раскрывает нового. Токен —
capability на чтение; он не даёт доступа к запуску, HITL или продолжению
разговора.

## Оценки ответов

`RateAssistantMessageUseCase` проверяет владельца разговора и наличие финального
ответа запуска (`get_message_by_run(role='assistant')`), принимает `1/-1/0` и
делает upsert либо удаляет строку. `ListMessageFeedbackQuery` возвращает
`run_id → rating` для восстановления кнопок после reload. Оценка не меняет
ответ и не влияет на запуск; это сигнал предпочтений пользователя.

## PostgreSQL-адаптер

Тот же пул `psycopg`, что и LangGraph; схема `app` задаётся явно.

| Операция | SQL-механика |
|---|---|
| `create` | `INSERT ... ON CONFLICT (conversation_id, idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING RETURNING` |
| `accept_with_input` | Одна транзакция: `INSERT ... ON CONFLICT DO NOTHING` запуска и `app.run_inputs (prompt, secret_refs)` (плюс `required_credentials`/`trace_*` в `app.runs`); при повторе — `SELECT ... FOR UPDATE` по ключу, сверка `command_fingerprint` и возврат зафиксированного статуса; `secret_refs` дозаполняются только если ещё `NULL` у `accepted`. С `conn` выполняется в уже открытой транзакции приёма (вложенный `conn.transaction()` — savepoint), без него открывает и коммитит свою |
| `claim` | Один `UPDATE ... WHERE status <> ALL(terminal) AND status <> 'awaiting_decision' AND (lease_expires_at IS NULL OR lease_expires_at <= now) RETURNING`; `CASE` по классу проверяет либо пользовательский лимит не-фоновых `running`, либо глобальную квоту `subagent`. При заданном лимите до `UPDATE` берётся `pg_advisory_xact_lock`: по `user_id` для интерактива и общий `run-claim:subagent-quota` для фона; без лимитов pre-read не делается |
| `heartbeat` | `UPDATE ... WHERE leased_by = $worker AND status = 'running' AND attempt = $attempt RETURNING` |
| `heartbeat_status` | Один `UPDATE app.runs SET lease_expires_at=..., updated_at=... WHERE run_id=$id AND leased_by=$worker AND status='running' AND ($attempt IS NULL OR attempt=$attempt) RETURNING cancel_requested_at IS NOT NULL, steer_requested_at IS NOT NULL, EXISTS(SELECT 1 FROM app.deleted_users WHERE user_id=r.user_id)` (см. `RunHeartbeatStatus`) |
| `get_many` | Один `SELECT ... FROM app.runs WHERE run_id = ANY($ids)` с дедупликацией id; отсутствующие пропускаются |
| `transition` | `UPDATE ... WHERE status <> ALL(terminal) AND ($worker IS NULL OR leased_by = $worker) AND ($attempt IS NULL OR attempt = $attempt)`; терминальный переход снимает `steer_requested_at`. Если строка не обновлена и статус уже равен целевому, идемпотентный повтор сверяет `attempt`, а `worker_id` — только при непустом `leased_by` (после терминала lease уже `NULL`) |
| `touch_last_seq` | `SET last_seq = GREATEST(last_seq, $seq), updated_at = $now` — отдельный метод порта для прямых обновлений; путь `record` курсор не дублирует |
| `find_latest_by_conversation` | `WHERE conversation_id = $id ORDER BY created_at DESC, run_id DESC LIMIT 1` — последний запуск в любом статусе |
| `find_last` | `WHERE run_id = $id AND kind = $kind ORDER BY seq DESC LIMIT 1` — причина терминального исхода из журнала |
| `requeue` | Одна транзакция: `UPDATE ... SET status='accepted', resume_payload=$json ... WHERE status='awaiting_decision' RETURNING`; `app.run_inputs` не меняется — снимок `secret_refs` остаётся до терминала |
| `reconcile_stale` | `running` с истёкшим lease и `resume_count` ниже лимита возвращается в `accepted` с `resume_payload`-маркером `checkpoint_resume`; вход (`prompt`, `secret_refs`) сохраняется до терминала; после лимита — `interrupted(lease_expired)` и удаление входа |
| `append` | Одна транзакция: `SELECT ... FROM app.runs WHERE run_id=$id FOR UPDATE`, проверка `lease`/`attempt`, `INSERT ... ON CONFLICT (event_id) DO NOTHING RETURNING seq` со сдвигом занятого `seq`, затем `UPDATE app.runs SET last_seq=GREATEST(last_seq, $last_seq), updated_at=COALESCE($now, updated_at)` |

Частичный уникальный индекс требует **того же предиката** в `ON CONFLICT`, иначе
PostgreSQL отвечает `there is no unique or exclusion constraint matching ...`.

Redaction текста очереди вынесен в единый
`src/infrastructure/persistence/runs/message_redaction.py`:
`REDACTED_CONTENT`, `REDACT_TERMINAL_MESSAGES_SQL` (один запуск),
`REDACT_TERMINAL_MESSAGES_MANY_SQL` (`run_id = ANY` для reconcile),
`REDACT_MESSAGES_SQL` и `CANCEL_QUEUED_MESSAGES_SQL`. Параметры — `(content,
now, run_id|run_ids)`; один источник SQL для финализатора, `transition`,
reconcile и `cancel_pending`, поэтому статус и redaction не расходятся между
путями.

## Конфигурация

| Переменная | По умолчанию | Смысл |
|---|---|---|
| `SISYPHUS_RUN_EXECUTION_MODE` | `worker` | `inprocess` — метка деградации без PostgreSQL: ход отклоняется, запуск не исполняется; `worker` — единственный режим исполнения (UI только принимает, исполняет отдельный процесс) |
| `SISYPHUS_WORKER_POLL_SECONDS` | `0.5` | Пауза опроса очереди |
| `SISYPHUS_WORKER_LEASE_SECONDS` | `30` | Lease; heartbeat — `lease/3` |
| `SISYPHUS_WORKER_CLAIM_BATCH` | `5` | Кандидатов за однопроходный `tick`; `run_forever` ограничен свободными слотами |
| `SISYPHUS_WORKER_MAX_CONCURRENT_RUNS` | `4` | Запусков одновременно в одном процессе |
| `SISYPHUS_MAX_ACTIVE_RUNS_PER_USER` | `5` | `running` одного пользователя; остальные ждут в `accepted` (`0` — без лимита) |
| `SISYPHUS_WORKER_ALLOW_MULTIPLE` | `false` | Несколько run-worker'ов на одной БД; memory-worker (куратор) остаётся один |
| `SISYPHUS_WORKER_LOCK_DSN` | DSN пула | Прямой DSN для advisory lock (обязателен при PgBouncer) |
| `SISYPHUS_WORKER_DRAIN_SECONDS` | `30` | Ожидание активных запусков после SIGTERM |
| `SISYPHUS_WORKER_DELTA_FLUSH_MS` | `100` | Потолок паузы между записями батчированных дельт, мс; `0` — только порог символов |
| `SISYPHUS_WORKER_ID` | `host:pid` | Владелец lease |
| `SISYPHUS_APPROVAL_TTL_HOURS` | `24` | TTL proposals |

Запуск: `make worker` (`uv run python -m src.bootstrap.entrypoints.worker`). Entrypoint
выставляет режим `worker`, логирует resolved provider/model и выходит с кодом
`2`, если PostgreSQL недоступен; недоступная модель (`provider_unavailable` /
`model_unavailable`) пишется `WARNING` и не останавливает worker.

## Ограничения

- Один run-worker по умолчанию; несколько — с
  `SISYPHUS_WORKER_ALLOW_MULTIPLE=true`. Locks и следствия —
  [worker_instances](./worker_instances.md).
- `running` с истёкшим lease получает один checkpoint-resume на сегмент;
  `resume_count` отделён от `attempt`, поэтому HITL-resume после падения тоже
  восстанавливается один раз. После лимита — только `interrupted`.
- При недоступной БД финал удерживается до 10 с с backoff; более длинный
  сбой оставляет run `running` и передаётся reconcile (checkpoint-resume).
- Сбой записи истории в атомарном финале повторяется один раз; если история
  снова недоступна, run фиксируется как `degraded(history_write_failed)` без
  `final_reply` в атомарной транзакции. Ответ остаётся в `app.run_events`, а
  история повторяется отдельно best-effort и при доступности может появиться при
  статусе `degraded`. `completed` без восстановимой истории не появляется;
  не-атомарный in-memory путь ведёт себя так же.
- In-memory финализатор не поддерживает `final_reply`: история пишется отдельно
  и не входит в ту же единицу, что terminal run. Это ограничение in-memory
  адаптера (тесты и прямой вызов `RunWorker`), не PostgreSQL.
- Отмена кооперативная: worker проверяет флаг раз в `lease/3`.
- `superseded` для proposals не используется: вытеснение помечает их `expired`.

## Fail-closed без PostgreSQL

`inprocess` не исполняет ход: у запуска нет lease, метрик и атомарного финала,
а забрать его из очереди некому. Поэтому приём отклоняется до записи
(`RunExecutionUnavailableError`, `run_execution_unavailable`, 503) с сообщением
«Ход не принят: требуются PostgreSQL и worker.». Fallback на in-memory
хранилище по-прежнему логируется на уровне ERROR с `reason`/`requested`/
`effective`, чтобы потеря durable-контура была видна до первого хода.

Причина деградации хранится в `container.run_fallback_reason` и входит в
`RuntimeStatus.fallback_reason`: откат в память даёт `handle.fallback_reason`
(или `postgres_unavailable`), явный `inprocess` при живом PostgreSQL —
`mode_inprocess`, рабочий режим — `None`. UI выбирает текст по причине, поэтому
недоступная база не маскируется советом сменить режим.

## Профиль планировщика

Планировщик измеряется на prod-like стенде: `compose.loadtest.yml` +
`scripts/load/load_executor.py`/`load_stand.py` дают queue wait, execution и
throughput на реальном lease и PostgreSQL.

## Наблюдаемость

`AcceptTurnUseCase` получает `trace_context` (в wiring —
`run_span_context`, `phase='accept'`) и пишет accept-логи в `log_context`;
`executor.py` записывает `run.status` в спан. `stream_helpers._run_span_attributes`/
`_set_span_metrics` и `run_span_context` принимают атрибуты
`run.queue_wait_ms`/`run.checkpoint_ms` (metadata-ключи `queue_wait_ms`/
`checkpoint_ms`), но worker пока не передаёт их значения в metadata/metrics.
`run_span_context` создаёт спаны `run.claim`/`run.execute` и привязывает
`log_context` с `run_id`/`conversation_id`/`worker_id`/`attempt`.

## Тесты

- `tests/unit/application/test_run_coordinator.py` — accept/lease/heartbeat,
  reconcile, фильтрация дельт, Q1;
- `test_accept_turn.py` — durable-приём без исполнения, идемпотентность и
  отклонение хода вне режима `worker`;
- `tests/unit/application/test_fork_turn.py` — rewrite last message:
  `rewrite_last`, проверки цели/статуса/локального снимка, fingerprint и
  отклонения (`rewrite_unchanged`, `rewrite_ambiguous`, `rewrite_not_last`,
  `rewrite_stale_target`, `BusyError`, `IdempotencyConflictError`);
- `tests/integration/test_postgres_conversation_forks.py` — ветка и rewrite на
  PostgreSQL: конкурентный лок, идемпотентность и владелец;
- `tests/unit/test_run_execution_fallback.py` — fallback без PostgreSQL:
  режим `inprocess`, причина в `RuntimeStatus`, worker отсутствует, ход
  отклоняется без записи;
- `test_run_queries.py` — снимок/курсор, границы страницы, отказы;
- `test_worker.py` — исполнение, батчинг дельт по порогу и таймеру, хвост на
  cancel/steer, `input_missing`, resume, потеря lease;
- `test_resume_flow.py`, `test_lifecycle.py` — requeue решений HITL, отмена/TTL,
  отмена остатка очереди при финале, fencing по `attempt` в `transition` и
  `clear_steer`;
- `tests/integration/test_postgres_run_store.py`, `test_postgres_accept_atomicity.py`,
  `test_durable_runs_schema.py` — живой PostgreSQL: lease, вход, Q1-индекс,
  атомарность accept + input, fingerprint и идемпотентность;
- `tests/integration/test_postgres_run_store_policies.py` — merge бюджета паузы
  через `finalize` (пустой и существующий payload) и проверка владельца lease в
  идемпотентном `transition`, пока lease установлен;
- `tests/integration/test_postgres_run_queue.py` — очередь сообщений: лимит,
  доставка, `cancelled` после финала, fencing `clear_steer` и `transition`;
- `tests/integration/test_postgres_run_requeue_flags.py` — requeue сбрасывает
  cancel/steer-флаги, не меняет снимок `secret_refs` и не оставляет побочных
  записей при проигранной гонке;
- `tests/integration/test_postgres_run_races.py` — barrier-гонки
  cancel/TTL против claim, HITL-resume после падения и терминал reconcile с
  метрикой;
- `tests/unit/application/test_heartbeat_status_poll.py` — heartbeat-тик читает
  lease/tombstone/cancel/steer одним `heartbeat_status`, сбой дольше lease
  останавливает поток;
- `tests/unit/application/test_expire_stale_batching.py` — TTL-проход использует
  `get_many`/`expire_pending_many`/`list_run_ids_with_pending` и сохраняет
  fallback для узких двойников;
- `tests/unit/infrastructure/test_run_heartbeat_status_sql.py`,
  `tests/unit/infrastructure/test_run_status_indexes_batch_sql.py`,
  `tests/unit/infrastructure/test_message_redaction_sql.py`,
  `tests/unit/infrastructure/test_run_metrics_sql.py` — SQL-контракт
  heartbeat/батчей/redaction/метрик и порядок миграций 271–272;
- `tests/unit/test_run_metrics.py` — поля `RunMetrics`;
- `tests/unit/application/test_observability_accept_span.py` — accept-спан;
- `tests/contract/test_clean_architecture_contracts.py` — границы слоя.
