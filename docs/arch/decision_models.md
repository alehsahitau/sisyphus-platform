# Decision models: маршрутизация модели, автономия и auto-mode allowlist

> Слой `decision_models` — типизированная оценка состояния через
> `TypeSafeClassifier`, `OpenAIClassifier` или `GoogleGenAIClassifier`. Он
> выключен по умолчанию (`enabled=false` — ноль вызовов классификатора) и
> подключается фича-флагом, не меняя полномочия инструментов и HITL.

## Потребители

- `DecisionModelRouterMiddleware` (наследник LangChain
  `ModelRouterMiddleware`) выбирает модель маршрута до первого вызова модели.
  Сбой классификатора — **fail-open**: маршрут очищается, запрос идёт в
  основную модель, причина пишется `WARNING` без payload.
- `DecisionModelAutoModeMiddleware` (наследник `AutoModeMiddleware`) проверяет
  вызовы инструментов из allowlist. Сбой, таймаут, отказ или отсутствие ответа —
  **fail-closed**: инструмент не исполняется, агент получает
  `ToolMessage(status='error')` с `error_code=decision_model_unavailable`.
  Синхронный путь при активной политике тоже fail-closed. Allowlist строится
  composition root'ом только из read-only инструментов `TOOL_CRITICALITY`;
  `interrupt_on` и `side_effect_tools` исключаются. Auto mode блокирует вызов,
  но не является approval и не обходит HITL.
- `SkillAutoModeGate` (`src/infrastructure/decision_models/skill_automode.py`) —
  auto-mode durable-предложений скилл-куратора. Сначала проверяются флаги
  (`DECISION_MODELS_ENABLED` + `skill_automode_enabled`, файловая память,
  куратор и пользовательский `automode_enabled`), пауза, scope, сканер,
  `tools_changed`, источники, базовая ревизия и лимит применений за задачу.
  Только затем классификатор отвечает на вопрос о безопасности авто-применения
  с `run_id=str(job_id)` (бюджет — на задачу куратора). Разрешение требует
  вероятность ≥ `automode_min_confidence` пользователя и риск
  `1 - вероятность` ≤ `skill_automode_max_risk`; `create` допускается только
  при `skill_automode_allow_create=true` и scope `create_and_patch`. Любой
  отказ/таймаут/`killed`/исчерпание бюджета/отсутствие или NaN ответа —
  fail-closed `error`, скилл не применяется.
- `SmartSteerTriageClassifier` (`src/infrastructure/decision_models/steer_triage.py`) —
  триаж сообщения, пришедшего в активный запуск: один вопрос `Choice` с метками
  `additive_hint` и `side_branch`. В `state` уходят только два обрезанных
  пользовательских текста (запрос активного запуска до 2000 символов и новое
  сообщение до 4000, с явным маркером обрезки); документы, результаты
  инструментов, память, системные промпты и секреты туда не попадают.
  Требуются `DECISION_MODELS_ENABLED=true` +
  `DECISION_MODELS_STEER_TRIAGE_ENABLED=true`; при выключенном мастере/флаге
  или неактивном guard классификатор не вызывается. `SIDE_BRANCH`
  возвращается только при `choice='side_branch'` и уверенности ≥
  `DECISION_MODELS_STEER_TRIAGE_SIDE_BRANCH_MIN_CONFIDENCE` (дефолт `0.8`,
  диапазон `0.5..1.0`). Любой другой статус, таймаут, отказ, исчерпанный
  бюджет, исключение, пустой/неизвестный выбор, NaN или значение вне `[0, 1]`
  дают `ADDITIVE_HINT` — сообщение идёт в обычную durable-очередь. Логи
  содержат только `code`, `run_id`, `outcome`, `confidence`, `fallback`,
  `reason`, `backend`, `duration_ms`, `error_type` без текста. `SIDE_BRANCH`
  никогда не запускает ветку сам: `TriageActiveRunMessageUseCase` создаёт
  pending-предложение (`app.steer_branch_proposals`, лимит
  `DECISION_MODELS_STEER_TRIAGE_MAX_SIDE_BRANCH_PER_RUN`, дефолт `3`) и
  показывает карточку владельцу; отдельной таблицы событий
  `app.decision_events` нет — наблюдаемость идёт структурными логами.
- **SpeculativeFork** (`src/infrastructure/decision_models/fork_advisor.py`
  `ForkAdvisor`, `fork_adjudicator.py` `BranchAdjudicator`,
  `src/application/speculative_fork/`) — совет по ветвлению после завершённого
  обычного хода и reverse-арбитраж двух спекулятивных ответов. Включается только
  при `DECISION_MODELS_ENABLED=true` + `DECISION_MODELS_FORK_ADVISOR_ENABLED=true`;
  авто-запуск двух read-only веток — дополнительно при
  `DECISION_MODELS_SPECULATIVE_FORK_ENABLED=true`. При выключенном мастере/флаге
  классификатор не вызывается (ноль вызовов) и записи не создаются. `ForkAdvisor`
  получает в `state` только два обрезанных до 2000 символов пользовательских
  текста (последний запрос и финальный ответ с маркером `… [truncated]`);
  вопрос `fork_advice` (`Choice`: `no_fork` / `propose_fork` /
  `speculative_auto_fork`) требует `confidence >= fork_advisor_min_confidence`
  (дефолт `0.75`, диапазон `0.5..1.0`). Любой не-OK статус, таймаут, отказ,
  исключение, NaN, неизвестный/невалидный ответ, низкая уверенность или
  недостаточный контекст (ответ <80 символов, пустой запрос) дают `NO_FORK`;
  при `speculative_fork_enabled=false` совет `speculative_auto_fork` понижается
  до `propose_fork`. Успешное решение пишет INFO `fork_advisor_decision`
  (`run_id`, `outcome`, `confidence`, `backend`, `duration_ms`), деградация —
  WARNING `fork_advisor_fallback` (`run_id`, `status`, `backend`,
  `duration_ms`, `error_type`) без текста. `PROPOSE_FORK` создаёт durable
  `fork_groups` (`kind='proposal'`, без запуска run/веток);
  `SPECULATIVE_AUTO_FORK` — группу `kind='speculative'` и две ветки (`direct` —
  исходный запрос, `alternative` — запрос с нейтральной инструкцией
  рассмотреть другой подход), переотвечающие последний пользовательский запрос
  с контекстом до него. Ветки идут под скрытой read-only спекой
  `speculative_fork_assistant` (`allowed_roles=('system',)`, `system_only`, без
  side-effect/HITL/MCP/subagents/skills, `filesystem_mode='read_only'`) с
  `execution_class='speculative_fork'`. `BranchAdjudicator` дважды спрашивает
  `Choice` `winner` (`a`/`b`/`tie`) по обрезанным до 4000 символам ответам:
  прямой порядок (`a` — ветка 0) и обратный (`a` — ветка 1). Победитель
  возможен только при согласии обоих вызовов на одной ветке и уверенности не
  ниже `speculative_fork_adjudication_min_confidence` (дефолт `0.7`,
  `0.5..1.0`); явный tie, расхождение, низкая уверенность, NaN или невалидный
  ответ дают `tied`, а технический сбой классификатора — `failed` без выбора
  победителя (`adjudicator_unavailable`/`adjudicator_error`). Один
  completed-ответ при втором failed/cancelled становится победителем без
  классификатора; при обоих failed группа `failed(branches_failed)`. Логи
  `fork_adjudication_call` и `fork_adjudication_result` содержат только
  структурные поля (`group_id`/`run_id`, `order`, `choice`, `confidence`,
  `outcome`, `winner_index`, `reason`, `backend`, `duration_ms`, `error_type`);
  отдельной таблицы `app.decision_events` нет. Карточки/действия владельца —
  owner-scoped `ListForkGroupsQuery`/`GetForkGroupQuery`/
  `ResolveForkProposalUseCase`/`AdoptSpeculativeBranchUseCase`
  (`ListForkGroupsQuery.enabled` отражает собранность ForkAdvisor для
  UI-ожидания после терминала); до `adopted_at` ветка скрыта из истории, поиска,
  списка запусков и кураторов/триггеров.
- **AdaptiveAutonomy** (`src/infrastructure/decision_models/autonomy.py`
  `AdaptiveAutonomyGate`, `src/application/autonomy/policy.py`,
  `src/application/autonomy/hitl.py` `AutonomyHitlService`) — авто-резолв
  **не-P0** HITL-действий через decision model. Включается только при
  `DECISION_MODELS_ENABLED=true` + `DECISION_MODELS_AUTONOMY_ENABLED=true`; при
  выключенных флагах, `guard=None`/неактивном guard или режиме пользователя
  `manual` классификатор не вызывается (ноль вызовов). Режимы `AutonomyMode`:
  `manual` (дефолт, прежний HITL), `high` и `unattended` — пороги уверенности
  `autonomy_high_min_confidence` (дефолт `0.9`) и
  `autonomy_unattended_min_confidence` (дефолт `0.75`). Детерминированная
  политика P0/allowlist (`evaluate_autonomy_policy`) не доверяет модели:
  `propose_support_issue`, MCP `destructive`, `execute`, неизвестные виды,
  секции, инструменты и риск → `p0` и жёсткий HITL (классификатор не
  вызывается). Риск MCP фиксируется в `evidence.risk` при создании карточки
  (`ProposalService`): для пользовательских MCP берётся сохранённый риск из
  реестра владельца запуска (строго по `user_id` и alias), для прочих MCP —
  классификация по имени, при расхождении — более строгий класс; при
  отсутствии в реестре или ошибке чтения пишется `risk='unknown'` с `WARNING`
  без аргументов вызова. Политика не угадывает риск MCP по имени:
  отсутствующий или непонятный `evidence.risk` (включая старые
  pending-карточки) всегда даёт `p0` (`mcp_unknown_risk`). Не-P0 allowlist
  платформы — только MCP-инструменты с риском `read`/`write`; недопустимый
  для режима семейство получает `ask_user` (`mode_not_allowed`). Выбор режима
  можно сохранить и при выключенной фиче:
  предпочтение хранится, но `AutonomySettingsView.feature_enabled=false`, и
  гейт не применяет автономию. Вопрос «Безопасно ли выполнить это действие без
  подтверждения пользователя?» получает только безопасные метаданные
  (`proposal_kind`, `section`, `tool_name`, риск-класс, `rationale` до 500
  символов) без аргументов, документов, текстов диалога и секретов. Вероятность
  ≥ порога даёт `silent_execute` (`classifier_safe`); любой не-OK статус,
  таймаут, отказ, исключение, пустой/NaN/вне `[0,1]` ответ, низкая уверенность
  или невалидный порог → `ask_user` (fail-closed). Авто-решение пишется
  `ResolveApprovalUseCase.execute_autonomy` (недоступен UI/HTTP) как
  `Decision(actor_kind='autonomy', autonomy_mode=..., autonomy_outcome='silent_execute')`
  в существующую `app.decisions`; отдельной таблицы событий
  `app.decision_events` нет. Логи `autonomy_decision`/
  `autonomy_decision_recorded`/`autonomy_partial`/`autonomy_requeued` содержат
  только структурные поля без контента. После фиксации `awaiting_decision`
  worker вызывает `AutonomyHitlService`: полностью решённый последний batch
  возвращается в очередь (`RunCoordinator.requeue`, решения в порядке
  `action_index`), частичный batch остаётся `awaiting_decision` человеку.
  Расходы пользователя (`GetUserSpendSummaryQuery`) читают `app.run_metrics`
  владельца за сегодня и 30 дней; `SpendLimitsConfig` остаётся декларацией
  (`limits_enforced=False`), enforcement не реализован.
- **CognitiveGearshift** (`src/infrastructure/decision_models/gearshift.py`
  `GearshiftAdvisor`, `src/agent_core/agents/middlewares/gearshift.py`
  `GearshiftMiddleware`) — динамическое переключение модели и/или reasoning
  effort между передачами `low/standard/high`. Пользователь выбирает
  «Лучший/авто» для модели (`modes.model='auto'` или `'best'`) и/или effort
  (`modes.reasoning='auto'`). Включается только при
  `DECISION_MODELS_ENABLED=true` + `DECISION_MODELS_GEARSHIFT_ENABLED=true`;
  при выключенном флаге классификатор не вызывается (ноль вызовов) и остаётся
  прежний baseline-выбор. Машина передач использует те же рантайм, kill switch
  и bounded-бюджет вызовов на `run_id`, что и остальные decision models;
  отдельной таблицы событий нет — только структурные логи без текста промпта,
  документов, аргументов инструментов и секретов. UI-путь: при включённых флагах
  `UserLLMProviderService.catalog` добавляет первой синтетическую опцию
  `id='auto'` (`preferred=False`, независимо от политики пользовательских
  провайдеров), селектор показывает её как «Лучший (авто)»/`Best (auto)` и
  отправляет `modes.model='auto'` с выбранным reasoning (`auto` или явный
  уровень). Выключенный или некорректно настроенный слой опцию не добавляет, и
  сохранённый выбор откатывается на preferred/первую модель.

### Запрошенный и разрешённый выбор

`SelectionResult` и `app.runs` хранят раздельные `requested_model`/
`requested_reasoning` и resolved `provider`/`model`/`reasoning`: `'auto'`
пользователя не попадает в `app.runs.model`/`reasoning` как модель или уровень,
а остаётся в `requested_*` (`'auto'` либо явное значение). При
`modes.model='auto'|'best'` baseline-провайдер берётся из `AgentSpec` или
`default_provider` (нормализация `qwen3`→`ollama`), baseline-модель — из
`default_models[provider]`; ACL агента проверяется как обычно. Обычный выбор
пишет разрешённую модель в `requested_model`, нормализованный reasoning — в
`requested_reasoning`; поля `gearshift_gear` (ступень на старте, `''` — машина
передач не активна/fallback) добавляет миграция `351_gearshift`. Старые вызовы
без `requested_*` наследуют resolved-значения.

### Начальный резолв на приёме

`AcceptTurnUseCase` и `StartForkedTurnUseCase` вызывают `GearshiftResolverPort`
только когда запрошен auto-режим модели или effort. `GearshiftAdvisor` задаёт
классификатору один вопрос `Score` `complexity` с тремя критериями
(простая/стандартная/сложная задача); в `state` уходит только обрезанный до
2000 символов пользовательский текст с маркером `… [truncated]`, без истории,
документов, результатов инструментов и секретов. Порог `≤ gearshift_low_threshold`
даёт `low`, `≥ gearshift_high_threshold` — `high`, середина — `standard`
(дефолты `0.5`/`1.5`, инвариант `low < high` в `0..2`). Для auto-модели
`gearshift_route_<gear>` указывает id маршрута из `routes`: provider/model
маршрута заменяют baseline только если заданы; пустой route оставляет baseline.
Для auto-effort `gearshift_effort_<gear>` задаёт уровень (дефолты
`low`/пусто/`high`; пусто означает `'auto'`/не переопределять профиль).
Явные модель или reasoning не меняются. Успех пишет INFO
`gearshift_initial_resolved` (`code`, `run_id`, `gear`, `score`,
`model_changed`, `effort_changed`, `backend`, `duration_ms`); любой не-OK
статус (`disabled`/`killed`/`budget_exhausted`/`timeout`/`refused`/`error`),
исключение, kill switch или отсутствующий/NaN/вне диапазона ответ дают
fail-open baseline с `gearshift_gear=''`, `fallback=true` и WARNING
`gearshift_initial_fallback` (`run_id`, `reason`, `backend`, `duration_ms`,
`error_type`) без текста. В приёме `credentials`, `secret_refs` и запись
запуска строятся по resolved-провайдеру/модели, а проверка явного reasoning
выполняется по resolved-модели; auto-effort не валится по capability —
middleware мягко пропустит недоступный уровень.

### Middleware передач и Semantic Circuit Breaker

`GearshiftMiddleware` получает `Guard`, узкую frozen `GearshiftPolicy`
(пороги, `classify_every_calls`, `min_dwell_calls`, `max_shifts`,
`breaker_repeats`, effort-уровни) и частичную карту `models_by_gear` из
маршрутов. Активация — только если запрошен auto модели/effort и executor
передал в `RunnableConfig.configurable` непустой `gearshift_gear`
(`low|standard|high`); иначе middleware no-op и не вызывает классификатор.
Executor прокидывает `gearshift_requested_model`, `gearshift_requested_reasoning`
и `gearshift_gear` в configurable для `stream` и `resume` (из `RunRequest`/
`ResumeRequest`, которые worker заполняет из `RunRecord`). Отсутствие
`modes.reasoning` нормализуется в `'auto'`, поэтому при включённом подфлаге
ходы без явного пикера (включая триггеры) тоже управляются по effort; модель
без `modes.model='auto'|'best'` остаётся явной/baseline. Состояние графа
`gearshift` и `gearshift_effort` — только JSON-примитивы (ступень, счётчики,
булевы флаги, `run_id`, хэши сигнатур, ограниченное окно 4); текст сообщений и
аргументы инструментов не сохраняются.

На каждом вызове модели (`abefore_model`) счётчики вызовов растут; плановая
классификация сложности запускается не чаще `classify_every_calls` вызовов
(и немедленно на новый `HumanMessage`, кроме первого вызова запуска — стартовая
ступень уже классифицирована на приёме). Решение сдвига чистое: не более одной
ступени за шаг (`low↔standard↔high`), пауза `min_dwell_calls` вызовов,
лимит `max_shifts` за запуск; причина (`already`/`dwell`/`max_shifts`/`shift`)
попадает в DEBUG/INFO. Успешный сдвиг пишет INFO `gearshift_shift` (`code`,
`run_id`, `from_gear`, `to_gear`, `score`, `shifts_used`, `reason`); сбой,
не-OK статус, kill switch или невалидный `Score` не меняет ступень, пишет
WARNING `gearshift_classifier_fallback` без текста и сбрасывает интервал.
Модель на вызове подменяется на `models_by_gear[gear]` в `wrap_model_call`
только для auto-модели и только при наличии модели ступени (иначе baseline).
Для auto-effort middleware выставляет `gearshift_effort` (уровень передачи или
`auto`); `ReasoningEffortMiddleware` читает его из `request.state` приоритетнее
run-level `configurable['reasoning']`, сохраняя capability-проверку и мягкий
пропуск для выбранной модели. Явный reasoning пользователя middleware не
переопределяет.

**Semantic Circuit Breaker** детерминирован и работает без классификатора,
при kill switch и исчерпанном бюджете: middleware хэширует последний ответ
assistant (нормализованный текст + имена/аргументы tool calls) и результаты
его инструментов после последнего `HumanMessage`, добавляет SHA-256 сигнатуру
в ограниченное окно и при `breaker_repeats` одинаковых подряд (дефолт `2`)
открывает breaker. При открытии, если ступень ниже `high`, `shifts_used <
max_shifts` и нужная модель/effort доступны в auto-режиме, один раз
принудительно включается `high` с инкрементом `shifts_used`; событие
`gearshift_breaker_open` (`code`, `run_id`, `gear`, `from_gear`, `repeats`,
`shifts_used`, `forced`) пишется WARNING. Пока breaker открыт, классификатор
и сдвиги не выполняются; новый `HumanMessage` сбрасывает breaker, сигнатуры и
интервал классификации (счётчик `shifts_used` сохраняется до конца запуска).
Синхронный путь middleware безопасен: только инициализация состояния и
применение уже выбранной ступени без классификатора. Все методы fail-open:
исключение или невалидный ответ классификатора не роняют запуск и не меняют
текущую модель/effort.

## Backend'ы, локальный Jev и адресация app-соединения

`DECISION_MODELS_BACKEND` / `DECISION_MODELS_DRIVER`:

- `typesafe` — `TypeSafeClassifier`; модель по умолчанию `jev-latest`.
  Локальный Jev из llama.cpp подключается через `base_url=http://127.0.0.1:<port>`
  (loopback HTTP разрешён; SDK получает placeholder-ключ `local`, если ключ не
  задан и endpoint явно без auth/loopback). Внешний endpoint требует HTTPS и
  `DECISION_MODELS_API_KEY`.
- `openai` — `OpenAIClassifier` (`/decisions`), требует `model`; `base_url`
  необязателен. Для OpenAI-совместимого loopback/no-auth соединения (локальный
  llama.cpp) ключ не требуется: SDK получает placeholder `local`, который не
  хранится в конфиге/логах. Внешний endpoint без ключа — типизированный отказ.
- `google` — `GoogleGenAIClassifier`, требует `model` и ключ; `base_url`
  необязателен (например, каталог/шлюз OpenCode).

Новый путь — адресация app-соединения из `ProviderCatalog`:
`DECISION_MODELS_PROVIDER` + `DECISION_MODELS_MODEL` + `DECISION_MODELS_DRIVER`
(поля `provider`, `model`, `driver`). Тогда `base_url`/`api_key` в конфиге не
дублируются: endpoint, протокол и ключ разрешает единый `ModelResolver` с
`purpose=internal` (только app-соединения); `driver=typesafe|openai` требует
`protocol=openai_chat`, несовпадение протокола или неизвестный driver/модель —
`DecisionModelConfigError`, без fallback на чат-модель.

Старые поля `backend`/`base_url`/`api_key`/`model` остаются совместимыми: они
мапятся на синтетическое соединение-алиас (`legacy_endpoint`) в той же фабрике
классификатора. `DECISION_MODELS_DRIVER=''` означает взять `backend`;
`DECISION_MODELS_NO_AUTH=true` подтверждает endpoint без ключа. Фабрика
`build_decision_classifier(config, resolver=...)` получает разрешённый endpoint
(`driver`, `model`, `base_url`, credential, `auth_required`) и вызывает
драйвер-билдер; `build_decision_models(..., resolver=...)` подключает её к
каталогу.

Пакеты интеграций импортируются лениво в выбранной ветке. Конфигурация без
ключа/модели/валидных маршрутов выключает слой с `WARNING`
(`decision_models_disabled_misconfigured`) и не роняет старт процесса.

## Флаги, политика и бюджет

Файла `config/decision_models.toml` нет: все значения — дефолты
`DecisionModelsConfig`, стенд задаёт их через `DECISION_MODELS_*`:

- `DECISION_MODELS_ENABLED` — мастер-флаг (по умолчанию `false`); при
  `enabled=false` классификатор не вызывается (ноль вызовов);
- `DECISION_MODELS_ROUTER_ENABLED`, `DECISION_MODELS_AUTO_MODE_ENABLED`,
  `DECISION_MODELS_STEER_TRIAGE_ENABLED`, `DECISION_MODELS_GEARSHIFT_ENABLED`,
  `DECISION_MODELS_AUTONOMY_ENABLED`, `DECISION_MODELS_FORK_ADVISOR_ENABLED`,
  `DECISION_MODELS_SPECULATIVE_FORK_ENABLED`,
  `DECISION_MODELS_SKILL_AUTOMODE_ENABLED` — независимые подфлаги, требуют
  мастер-флага; `autonomy_high_min_confidence`/`unattended_min_confidence`,
  `fork_advisor_min_confidence` (дефолт `0.75`) и
  `speculative_fork_adjudication_min_confidence` (дефолт `0.7`) ограничены
  `[0.5, 1.0]`; `DECISION_MODELS_SPECULATIVE_FORK_ENABLED` дополнительно
  требует `DECISION_MODELS_FORK_ADVISOR_ENABLED`; `skill_automode_allow_create`
  требует `skill_automode_enabled`, а `skill_automode_max_risk` ограничен
  `(0, 0.5]` (дефолт `0.2`); маршруты задаются
  `DECISION_MODELS_ROUTES__<ID>__PROVIDER|MODEL|CRITERIA`;
- `DECISION_MODELS_TIMEOUT_MS`, `DECISION_MODELS_MAX_CALLS_PER_RUN` —
  таймаут одного вызова и bounded LRU-бюджет по `run_id`;
- `DECISION_MODELS_MODEL`, `DECISION_MODELS_BASE_URL`,
  `DECISION_MODELS_API_KEY`, `DECISION_MODELS_PROVIDER`,
  `DECISION_MODELS_DRIVER`, `DECISION_MODELS_NO_AUTH` — legacy-поля и
  адресация app-соединения; при заданном `provider` поля `base_url`/`api_key`
  запрещены (адрес и ключ берутся из каталога).

`DecisionModelRuntime` проверяет политику до и после вызова классификатора,
применяет таймаут через `asyncio.timeout` и возвращает структурный
`DecisionModelCallResult` (`ok/disabled/killed/budget_exhausted/timeout/refused/error`).
`DecisionModelRuntimePolicy` — односторонний kill switch; политика доступна в
`AppContainer.decision_models_runtime` (`kill(reason)`, `set_enabled`). Логи
содержат `code`, `backend`, `run_id`, `duration_ms`, `error_type`, но не текст
сообщений, пользовательских текстов и аргументы инструментов.

## Composition root и состояние графа

`src/bootstrap/factories/decision_models.py::build_decision_models(resolver=...)`
собирает bundle; `build_agent_stack` передаёт единый `ModelResolver`/каталог
app-соединений. `build_agent_stack` передаёт собранные middleware в
`MiddlewareDependencies.extra_middleware` (в effective-стеке они идут в блоке
custom-middleware после `AgentToolPolicy` и до profile/tail). Маршрутные модели
строятся через `resolver.resolve_internal(provider, model)` и общий
`build_app_chat_model` (а не отдельный `get_chat_model` в обход); ошибка одного
маршрута пропускает его с `WARNING`, не роняя сборку. При `gearshift_enabled`
фабрика дополнительно собирает `GearshiftMiddleware` с моделями
`gearshift_route_*`: ошибка сборки одной ступени пропускает только её (WARNING
`decision_model_gearshift_route_skipped`), пустой маршрут оставляет baseline.
`build_gearshift_advisor(bundle)` отдаёт `GearshiftAdvisor` для run-стека
(accept/fork) только при включённых флагах; ошибка конфигурации выключает
резолвер WARNING-логом без падения старта.

`DecisionModelRouterMiddleware` хранит `model_route` в состоянии как обычный
JSON-словарь (`type`, `choice`, `probabilities`, `confidence`), а не как
Pydantic `ChoiceAnswer`: checkpoint `JsonPlusSerializer` пишет и читает
состояние без предупреждения о незарегистрированном msgpack-типе. Если
политика неактивна или классификатор недоступен, прежний маршрут очищается.

## Проверки

- `tests/unit/infrastructure/test_decision_models_config.py` — флаги, инварианты,
  секреты и env;
- `test_decision_models_classifier.py` — выбор backend, параметры локального
  Jev/OpenAI/Google, безопасные ошибки;
- `test_decision_models_provider_catalog.py` — адресация app-соединения
  `provider+model+driver`, loopback/no-auth llama.cpp, legacy mapping,
  protocol/driver mismatch и отсутствие секретов;
- `test_decision_models_runtime.py` — kill switch, бюджет, таймаут, отказ;
- `tests/unit/agent_core/test_decision_models_middleware.py` — router fail-open,
  auto-mode fail-closed/allowlist, реальный граф `create_agent` и JSON-состояние
  checkpoint;
- `tests/unit/bootstrap/test_decision_models_factory.py` — безопасный старт и
  сборка middleware;
- `tests/unit/infrastructure/test_skill_automode.py` — детерминированные ворота,
  fail-closed исходы, пороги уверенности/риска и `run_id=job_id`;
- `tests/unit/infrastructure/test_steer_triage_classifier.py` — порог
  `side_branch`, все статусы отказа и невалидные ответы → additive, приватность
  состояния (только два обрезанных текста) и структурные логи без текста;
- `tests/unit/domain/test_gearshift.py` — пороги `Score`, шаг/гистерезис/dwell/
  лимит передач, сигнатуры и детектор циклов;
- `tests/unit/infrastructure/test_gearshift_advisor.py` — выключенный слой,
  маршруты/effort, все отказы fail-open baseline и приватность `state`/логов;
- `tests/unit/agent_core/test_gearshift_middleware.py` — активация/no-op,
  плановые сдвиги, Semantic Circuit Breaker, JSON-состояние, подмена модели и
  reasoning в реальном графе `create_agent`;
- `tests/unit/application/test_gearshift_accept.py`,
  `tests/unit/application/test_fork_turn.py` — auto/best выбор, резолв на
  приёме/ветке, fallback, credentials по resolved-провайдеру и валидация
  явного reasoning;
- `tests/unit/infrastructure/test_gearshift_migration.py` — миграция
  `351_gearshift`, backfill, CHECK и SQL-колонки `app.runs`;
- `tests/unit/bootstrap/test_gearshift_wiring.py`,
  `tests/unit/bootstrap/test_decision_models_factory.py` — проводка advisor,
  middleware и auto-опции каталога по флагам, пропуск битого маршрута без
  падения старта;
- `tests/unit/application/test_llm_catalog_preference.py`,
  `tests/unit/ui_reflex/test_model_picker.py` — auto-опция каталога (поля,
  policy, отсутствие дубля), локализация, hint, `modes.model='auto'`, reload и
  fallback;
- `tests/unit/application/test_steer_triage.py` — очередь/fallback,
  pending-предложения, лимит, идемпотентность, явные `accept_branch`/
  `enqueue_now`/`dismiss` и ownership;
- `tests/unit/domain/test_autonomy.py`, `tests/unit/application/test_autonomy_policy.py` —
  режимы/приоритеты, явный non-P0 allowlist и P0 для support/destructive/
  неизвестных действий;
- `tests/unit/infrastructure/test_autonomy_gate.py` — выключенный слой/`manual`/
  P0 без вызова классификатора, `mode_not_allowed`, пороги high/unattended,
  fail-closed статусы/исключения/NaN/невалидный ответ, приватность `state` и
  структурные логи;
- `tests/unit/application/test_autonomy_settings.py` — owner-scoped настройки,
  дефолт `manual`, валидация режима, честный `feature_enabled`, логи;
- `tests/unit/application/test_autonomy_hitl.py` — авто-резолв MCP, P0 остаётся
  pending, частичный/полный batch и requeue, идемпотентность, сбои гейта/записи
  без падения;
- `tests/unit/application/test_resolve_approval_autonomy.py` — отказ для P0/
  non-side-effect, `actor_kind/mode/outcome`, идемпотентность, смешанный batch,
  неизменность данных;
- `tests/unit/infrastructure/test_autonomy_migration.py`,
  `tests/unit/infrastructure/test_autonomy_postgres_sql.py` — миграция 352,
  колонки/CHECK решений, каталог, владелец/удаление аккаунта и SQL-контракт;
- `tests/unit/application/test_spend_summary.py` — агрегаты за сегодня/30 дней,
  nullable `cost_usd`, ownership A/B, не-enforcing лимиты;
- `tests/unit/bootstrap/test_autonomy_wiring.py` — проводка гейта/настроек/
  сводки и безопасный старт при выключенном или неисправном слое;
- `tests/unit/domain/test_speculative_fork.py` — советы/понижение, reverse-
  матрица (согласие/расхождение/tie/порог/NaN), стратегии/обрезка;
- `tests/unit/infrastructure/test_fork_advisor_classifier.py`,
  `test_fork_adjudicator_classifier.py` — флаги, пороги, все статусы отказа,
  reverse-порядок, приватность `state` и структурные логи;
- `tests/unit/application/test_speculative_fork.py`,
  `test_fork_adjudication.py`, `test_worker_fork_hooks.py` — eligibility,
  идемпотентные proposal/speculative, скрытость/adopt, атомарный запуск веток,
  CAS и исходы арбитража, хуки worker'а;
- `tests/unit/bootstrap/test_speculative_fork_wiring.py` — read-only спека,
  фильтрация инструментов, проводка сервисов и запросов по флагам;
- `tests/unit/infrastructure/test_fork_groups_migration.py`,
  `test_fork_groups_postgres_sql.py` — миграция 353/каталог/удаление, SQL
  репозитория, скрытые фильтры и выборки кураторов/триггеров;
- `tests/integration/test_postgres_speculative_fork.py` — живой PostgreSQL:
  ownership, CAS, скрытость и adopt веток.
