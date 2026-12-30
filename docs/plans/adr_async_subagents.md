# ADR: durable async-делегирование саб-агентов через `app.runs`

| Поле | Значение |
|---|---|
| Статус | реализовано: выбор D зафиксирован; синхронный контур удалён |
| Основа | `docs/arch/src_application_subagent_tasks.md`, [events](../reference/events.md) |
| Связанные документы | [план реализации фоновых задач](../arch/src_application_subagent_tasks.md), [plan.md](plan.md), [events](../reference/events.md), [src_agent_core_agents](../arch/src_agent_core_agents.md) |

Документ закрывает условие из `docs/plans/plan.md`: фоновый async-режим
саб-агентов отложен до отдельного ADR о параллельном исполнении и
восстановлении.

## Контекст

До перехода на durable-режим делегирование саб-агентам было синхронным:
`AgentCapabilities.subagents` (`SubAgentSpec`) публиковал воркеров родителю
через `task_<name>` или нативные `SubAgent`/`CompiledSubAgent`. Вызов
инструмента исполнял граф субагента внутри родительского `run`: worker-слот
был занят, пока воркер не закончит, а падение или рестарт worker-а обрывал и
родителя, и субагента.

В платформе уже были декларативные sandbox-воркеры
(`src/agent_core/registry/workers.py`): `code_worker`, `data_analyst`,
`doc_analyst` и benchmark-only `integration_worker`; их инструменты собирает
composition root (`src/bootstrap/factories/sandbox_workers.py`,
`agent_stack.py`), лимиты — 30/25. Проверка предлагаемых действий до HITL
теперь описывается generic-политикой `PreActionReviewPolicy` и
`PreActionReviewerSpec`, а платформенные спеки ревьюера по умолчанию не
подключают.

Требования к целевому режиму:

1. пользователь продолжает диалог, пока воркеры работают;
2. задача и результат переживают рестарт worker-а, перезагрузку страницы и
   падение родительского запуска;
3. воркеры сохраняют промпты, инструменты, лимиты и изоляцию;
4. качество не ниже синхронного контура на парных сценариях;
5. единственный владелец исполнения — `app.runs` с fencing
   `(worker_id, attempt)`, без второго оркестратора и без Redis.

Ограничения платформы: `app.runs` — единственный владелец запусков и очереди;
приём запуска, HITL-решение и удаление аккаунта должны оставаться в одной
транзакционной границе PostgreSQL; HITL-пауза и удаление данных не могут
зависеть от внешнего сервера.

## Рассмотренные варианты

| Вариант | Плюсы | Минусы | Вердикт |
|---|---|---|---|
| A. LangGraph/LangSmith Agent Server | Нативные `AsyncSubAgent`/`AsyncSubAgentMiddleware`, уведомления, очередь | Второй владелец запусков; standalone требует `REDIS_URI`, `DATABASE_URI`, `LANGSMITH_API_KEY` и `LANGGRAPH_CLOUD_LICENSE_KEY`, доступ к лицензионному серверу вне air-gapped; разрыв транзакций HITL и удаления аккаунта; уведомления помечены beta | Отклонён |
| B. Свой Agent Protocol фасад поверх `app.runs` | Можно взять штатный `AsyncSubAgentMiddleware` | HTTP-слой и авторизация внутри процесса; уведомлений всё равно нет; дополнительная поверхность без выигрыша | Отклонён |
| C. Подменить SDK-клиент внутри `AsyncSubAgentMiddleware` | Меньше кода | Зависимость от приватных деталей и beta-API upstream | Отклонён |
| D. Свой middleware + `app.runs` + `app.subagent_tasks` | Одна транзакция приёма; существующие lease, отмена, checkpoint и учёт; нет второго владельца исполнения | Протокол доставки, пробуждения и восстановления пишем и тестируем сами | **Принят** |

Дополнительно отклонены как самостоятельные решения:

- передача результата через `app.run_messages` — хвост очереди отменяется на
  терминале запуска, лимит 3 сообщения, и сообщение выглядит как
  пользовательское;
- только терминальный хук `on_run_terminal` без sweep — хук вызывается после
  коммита, его сбой глотается, а `reconcile_stale` закрывает запуски в обход
  хука; истину восстанавливает только sweep;
- проверка действия в `after_model` — LangChain выполняет `after_model` в
  обратном порядке относительно HITL-узла, поэтому проверка прошла бы уже
  после одобрения; для гейта до HITL нужен `awrap_model_call`.

## Основания

Документация LangChain и установленная версия `deepagents==0.7.53`:

- standalone Agent Server требует Redis, БД, LangSmith API key и лицензию;
- `AsyncSubAgentMiddleware` из `deepagents==0.7.53` работает с удалёнными
  Agent Protocol серверами через LangGraph SDK и помечен beta; уведомления и
  webhooks требуют Agent Server;
- `_ParentNotifierMiddleware` добавляется `create_deep_agent` в каждый граф и
  активируется только при наличии родительской ссылки (`deepagents_parent` или
  `parent_thread_id` в metadata/configurable), после чего обращается к Agent
  Server. Платформа такую ссылку не передаёт и полагается на собственный
  протокол доставки.

Инварианты платформы закрепляют выбор D:

- один владелец исполнения — `app.runs` с fencing `(worker_id, attempt)`;
- приём запуска, вход и история фиксируются одной транзакцией
  (`TurnAcceptUnitOfWorkPort`, `AcceptTurnUseCase`);
- HITL идёт через `interrupt()`/`HumanInTheLoopMiddleware` и durable
  proposals, а удаление — через `app.*`-каскад и реестр удаления;
- `app.runs` уже даёт `runs_conversation_active_uniq` (один активный запуск
  на разговор), lease/reconcile, отмену и учёт расхода;
- одинаковые имена инструментов и статусов оставляют переход на нативный
  Agent Server открытым, если условия ниже изменятся.

## Решение

Принять вариант D: саб-агент становится обычным durable-запуском `app.runs`
в скрытом разговоре (`conversation_kind='subagent'`) со своим LangGraph-тредом.
Связь «родитель → задача → запуск → доставка результата» хранит таблица
`app.subagent_tasks` и поколения входа `app.subagent_task_inputs`. Конкретный
контракт подсистемы — в [спецификации](../arch/src_application_subagent_tasks.md).

Ключевые элементы решения:

- `DurableSubAgentMiddleware` в `agent_core` даёт пять инструментов
  (`start_async_task`, `check_async_task`, `update_async_task`,
  `cancel_async_task`, `list_async_tasks`) и работает через порт
  `SubagentTaskPort`, объявленный в ядре; durable-адаптер и PostgreSQL-репозиторий
  живут в `src/infrastructure`, связывание — в `src/bootstrap`.
- Родитель не ждёт воркера в своём worker-слоте: запуск дочернего run
  принимается в транзакции родительского инструмента и исполняется обычным
  worker-ом.
- Результат приходит родителю двумя путями: перед ближайшим вызовом модели
  (`abefore_model`), если родитель работает, или через continuation-запуск
  `subagent_followup` в родительском разговоре, если он простаивает.
- Доставка в БД не менее одного раза; дедупликация — в состоянии графа по
  каналу `subagent_deliveries` (`task_id → generation`) со стабильным id
  сообщения `subagent:{task_id}:{generation}`. Для агентов с async-делегированием
  режим checkpoint обязан быть `sync` (текущий дефолт
  `DEFAULT_CHECKPOINT_DURABILITY = 'async'` не подходит: ACK мог бы обогнать
  запись состояния).
- Терминальный хук только ускоряет settle и пробуждение; гарантию
  восстановления даёт sweep в `RunWorker._sweep_common`.
- Специализированные воркеры остаются декларативными спеками, но
  регистрируются скрытыми корневыми агентами с внутренними id
  (`subagent.<name>`); `ResolveAgentSelectionUseCase` отклоняет такие id из
  клиентских источников.
- Проверка предлагаемого действия до HITL вынесена в generic
  `PreActionReviewMiddleware` (`awrap_model_call`) с изолированным ревьюером
  `PreActionReviewerSpec`; конкретный ревьюер и триггеры задаются спекой, а
  платформенные спеки его по умолчанию не включают.
- Синхронный контур сохранён до этапа паритета и удалён этапом 9; после него
  новые задачи и continuation используют только durable-делегирование.

## Когда пересмотреть

Решение пересматривается, если одновременно появляется возможность снять его
главные ограничения:

1. LangGraph Server (Agent Server) становится владельцем **всех** запусков
   платформы, а не только саб-агентов;
2. принята лицензия и допустим доступ к лицензионному серверу в целевом
   контуре эксплуатации;
3. есть решение для транзакционного HITL, удаления аккаунта и экспорта
   данных, не разрывающее единую границу PostgreSQL;
4. контракт `AsyncSubAgentMiddleware` перестаёт быть beta и покрывает
   доставку результата без внешнего Agent Server.

Одинаковые имена инструментов и статусов позволяют заменить транспорт без
смены контракта. Отдельный триггер — расхождение принятого протокола доставки
с обновлённым контрактом `deepagents`/`langgraph`, зафиксированное в плане как
стоп-условие.

## Последствия

### HITL

- Воркер не создаёт HITL: непустой `interrupt_on` у `AsyncSubAgentSpec` —
  ошибка сборки. Попадание дочернего запуска в `awaiting_decision` — нарушение
  инварианта: запуск отменяется, задача закрывается как
  `failed/unexpected_interrupt`, ошибка логируется; вечно активной задачи не
  остаётся.
- Родитель в `awaiting_decision` не будится: результат доставляется перед
  следующей моделью после решения пользователя (HITL-resume).
- Pre-action review выполняется до HITL в `awrap_model_call`: `OK` пропускает
  ответ, `RISK` даёт ограниченную ревизию, после неё — обычный HITL с
  замечаниями; таймаут или ошибка дают явную пометку «Проверка не выполнена», а
  не `OK`. При resume одобрение, отклонение и редактирование не запускают
  ревью повторно. Вердикт привязан к `tool_call_id` и отпечатку
  `sha256(tool_name + canonical_args)`; при правке пользователем он относится
  к прежней версии.

### Удаление и экспорт

- FK задачи на скрытый разговор не удаляет скрытый разговор при удалении
  родителя: удаление разговора или аккаунта обязано сначала запретить новые
  старты, затем отменить запуски и дождаться fencing, затем удалить скрытые
  разговоры, checkpoints и workspace.
- `app.subagent_tasks` и `app.subagent_task_inputs` входят в `db/catalog.toml`,
  `account_data_registry.py` и seed `tests/integration/test_postgres_account_data.py`.
  В экспорт аккаунта включаются инструкция и результат, внутренние поля
  доставки — нет.
- Скрытый `subagent`-разговор не попадает под очистку по неактивности (как и
  `research`): результат живёт до удаления задачи, разговора или аккаунта.
- Уведомления `subagent_task_ready` (`artifact_type='subagent_task'`) входят в
  домен и CHECK-ограничение `app.notifications`; последнее расширение CHECK до
  миграции `357_subagent_tasks` — `349_skill_curator`.

### Ownership и ACL

- Идентичность только серверная: `user_id`, `conversation_id`, `parent_run_id`,
  `root_run_id`, workspace scope не являются аргументами инструментов; порт
  берёт их из серверного run-контекста.
- Чужой, удалённый и неизвестный `task_id` дают одинаковое «не найдено».
- Внутренние id воркеров (`subagent.<name>`) недоступны через клиентский
  выбор агента; приём задачи использует отдельный серверный путь.
- Два пишущих воркера в одном родительском разговоре не работают одновременно
  (`workspace_busy`, частичный уникальный индекс); scope workspace берётся из
  родительского разговора, а не из скрытого `conversation_id` воркера.
- Результат воркера — недоверенные данные: обёрнут `isolate_untrusted_block`,
  не является одобрением и сообщением пользователя, не меняет права и не
  расширяет полномочия. Подтверждаемые данные меняются только через
  существующий HITL.

### Наблюдаемость и API

- Спаны: `subagent_task.start`, `subagent_task.settle`,
  `subagent_task.deliver`, `subagent_task.wake`, `pre_action_review`.
  Атрибуты: `task_id`, `generation`, `agent_name`, `parent_run_id`,
  `root_run_id`, статус, `error_code`; тексты инструкций и результатов в логи
  и спаны не пишутся.
- Метрики: ожидание и длительность по агенту, доля ошибок и таймаутов,
  задержка доставки, число продолжений, повторные доставки, недоставленные
  старше 5 минут, вытеснение интерактива фоном.
- В `EventKind` не добавляется новый поток для фоновых задач: карточка
  строится из БД и композитного состояния; `DELEGATION_*` и
  `origin_subagent` остаются только для чтения старой истории, а
  `delegation.interrupt` — `reserved` без producer.
- HTTP view получает `background_tasks`; версия протокола и
  `view_schema_version` согласуются с `sisyphus-cli`, golden-снимок
  `tests/contract/test_view_wire.py` обновляется вместе с контрактом. В
  `GET /api/v1/conversations/{id}/view` поле additive; отмена —
  `POST /api/v1/conversations/{id}/background-tasks/{task_id}/cancel`.

## Сверка с текущим деревом

- **`app.messages` уже не `UNIQUE(run_id, role)`.** Миграция `216_run_messages`
  удалила это ограничение и создала частичный уникальный индекс
  `messages_run_assistant_uniq` на `(run_id) WHERE role = 'assistant'`.
  Пользовательских сообщений у запуска может быть несколько (очередь
  `app.run_messages`), но финальный ответ ассистента по-прежнему один на
  запуск.
- **`root_run_id` и `parent_run_id` не являются колонками `app.runs`.** Агрегат
  расхода по `root_run_id` опирается на связь через
  `app.subagent_tasks`/`app.subagent_task_inputs`, а не на колонку запуска.
- **Версия миграции.** Предыдущая платформенная миграция —
  `355_message_metadata`; следующая — `357_subagent_tasks` — создаёт
  таблицы и расширяет CHECK `conversations_kind`, `runs_execution_class`,
  `notifications_kind`, `notifications_artifact_type`.
- **Очередь и лимиты.** `_LIST_CLAIMABLE_SQL` реализует приоритеты и фоновые
  квоты (resume → aged `subagent` → `interactive`/`subagent_followup` →
  остальные → не-aged `subagent`). Дефолты `RunExecutionConfig`:
  `worker_max_concurrent_runs=4`, `worker_max_active_runs_per_user=5`; лимиты
  фоновых задач — `SubagentTasksConfig` (3 активных на разговор, 5 на
  пользователя, 2 одновременно `running` `subagent`, 2 фоновых слота, сроки
  900/1800 с, fan-in 60 с, 3 автопродолжения, 2 попытки пробуждения, текст
  6000/20000 символов, aging 120 с).
- **Видимость.** `src/application/conversations/visibility.py` задаёт
  `HIDDEN_CONVERSATION_KINDS`, `BACKGROUND_EXECUTION_CLASSES`,
  `SYSTEM_ORIGIN_EXECUTION_CLASSES`, `conversation_kind_for`; SQL-предикаты —
  `src/infrastructure/persistence/sql_visibility.py`. Матрица мест закреплена
  `tests/contract/test_visibility_matrix.py`: `search_conversations_by_title`
  ищет по `('chat','research')` и `subagent` исключает; пользовательские чтения,
  шаринг, fork/rewrite и оба куратора скрывают служебный вход
  `metadata.origin='subagent_followup'` до пагинации; ответ продолжения остаётся
  видимым.
- **Контракт платформы.** Проверка действий до HITL работает через generic
  `PreActionReviewMiddleware`; платформенные спеки (`assistant`,
  `support_assistant`, `research_assistant`) ревьюера не подключают. Воркеры
  остаются `code_worker`/`data_analyst`/`doc_analyst`/`integration_worker` и
  монтируются только при активном sandbox.
- **Проверки.** `tests/contract/test_sync_subagents_disabled.py` фиксирует
  удаление sync-контура и сохранность async/pre-action; профильные
  unit/integration-тесты — в `docs/arch/src_application_subagent_tasks.md`.

## Итоги проверки гипотез этапа 0

- **Checkpoint durability.** Подтверждено: `DEFAULT_CHECKPOINT_DURABILITY='async'`,
  а при `sync` следующий узел ждёт записи checkpoint; `async`/`exit` теряют
  запись при аварийном завершении процесса. Для агентов с async-делегированием
  сборка требует `sync`; глобальный дефолт не меняется.
- **Порядок middleware.** `awrap_model_call` выполняется до HITL-узла, поэтому
  pre-action review проходит до паузы подтверждения; `after_model` для этого
  не подходит из-за обратного порядка и HITL. `DurableSubAgentMiddleware`
  ставится в слой пользовательских middleware после core-слотов, не заменяя
  `SubAgentMiddleware`-слот.
- **Стрим ревьюера.** Наивный вызов модели ревьюера внутри `awrap_model_call`
  протекал токенами и черновыми tool-events в родительский поток. Ревьюер
  запускается изолированным compiled-графом под `nostream` с собственным
  namespace; regression-тест проверяет отсутствие утечки через реальный stream
  исполнителя.
- **Данные и видимость.** `UNIQUE(run_id, role)` в `app.messages` отсутствует;
  действует частичный уникальный индекс на assistant-ответ. Миграция `357`
  обновляет оба CHECK-ограничения `app.notifications`. `subagent_followup`
  скрыт из пользовательских чтений, шаринга, fork/rewrite и кураторов.
  Доставка опирается на checkpoint-маркер и монотонный ACK.

## Открытые вопросы

1. **Расход и `root_run_id`.** Достаточно ли join через
   `app.subagent_tasks`/`app.subagent_task_inputs`, или нужна колонка
   `root_run_id` в `app.runs` для частых агрегатов? Сейчас достаточно join;
   колонка не добавлялась.
2. **`cancel_source` при истечении срока.** Оставлено `cancel_source IS NULL`
   и `error_code='deadline_exceeded'`; CHECK не расширялся.
3. **FK от `parent_run_id`/`root_run_id`.** Осознанно нет FK из-за retention
   `app.runs` (180 дней, `purge_terminal_runs`); задачи живут по lifecycle
   разговора/аккаунта.
4. **Каталог данных.** `app.subagent_tasks` и `app.subagent_task_inputs` —
   `T1`, `sensitive`, retention `account`: задача `explicit`, входы `cascade`.
5. **Per-run autonomy.** В `app.runs` нет поля autonomy; пробуждение использует
   актуальные настройки владельца `app.user_autonomy_settings`.
