# Durable worker: один или несколько run-worker'ов

**Статус:** один run-worker по умолчанию; несколько — явным флагом.
**Код:** `src/bootstrap/entrypoints/worker.py`, `src/bootstrap/entrypoints/memory_worker.py`,
`src/infrastructure/persistence/runs/worker_lock.py`.

## Решение

- **Run-worker.** По умолчанию один процесс на БД: session-level
  `pg_try_advisory_lock(72401, 21)`, второй получает `EXIT_ALREADY_RUNNING = 4`.
  С `SISYPHUS_WORKER_ALLOW_MULTIPLE=true` глобальный lock не берётся, и на одну
  БД можно запускать несколько run-worker'ов.
- **Memory-worker (куратор памяти).** Всегда один процесс: отдельный lock
  `(72401, 22)`. Он обслуживает curation-loop файловой памяти, а не старый
  extraction; второй memory-worker не поддерживается.

Соединение lock'а открывается **прямо по `SISYPHUS_WORKER_LOCK_DSN`** (fallback —
DSN пула), а не через PgBouncer transaction mode: session-level lock не переживает
мультиплексирование. Оно удерживается на всё время работы; падение процесса
освобождает его автоматически, штатная остановка снимает в `finally`.

## Почему несколько run-worker'ов безопасны

- `claim` — атомарный `UPDATE ... RETURNING`: один запуск забирает ровно один
  процесс.
- Владение попыткой — `(worker_id, attempt)`: запись события, heartbeat и финал
  проверяют обе части, протухшая попытка не дописывает журнал.
- Восстановление после обрыва ограничено отдельным `resume_count`, а не
  `attempt`: HITL-resume после падения получает ровно одну checkpoint-попытку,
  не теряя решения в `resume_payload`.
- Лимит пользователя (`max_active_runs_per_user`) сериализован
  `pg_advisory_xact_lock` по `user_id`, поэтому два процесса не превышают 5.
- `seq` журнала сериализуется `FOR UPDATE`, а terminal/отмена/TTL/reconcile пишут
  статус, `run.terminal` и метрику одной транзакцией — второго terminal-события
  или терминала без журнала не появляется.
- `reconcile_stale`, `delete_stale_inputs`, `expire_stale_proposals`
  идемпотентны: повторный проход не меняет результат.

## Что это значит для пользователя

- Один процесс исполняет до `max_concurrent_runs` запусков одновременно
  (`SISYPHUS_WORKER_MAX_CONCURRENT_RUNS`, по умолчанию 4); остальные ждут.
- Один пользователь держит не больше `SISYPHUS_MAX_ACTIVE_RUNS_PER_USER`
  (по умолчанию 5) одновременно `running`; шестой и следующие остаются в
  `accepted` — в UI это «подготовка». Очередь ожидания не ограничена.
- Несколько run-worker'ов дают больше слотов и позволяют rolling restart, но не
  отменяют очередь: при 20 пользователях с задачами суммарные слоты всё равно
  конечны.
- На SIGTERM процесс перестаёт брать новые запуски, ждёт активные
  `drain_timeout`; незавершённые остаются `running`, затем reconcile делает одну
  попытку checkpoint-resume, а после лимита — `interrupted`.
- Пауза HITL не занимает слот: пока пользователь думает над карточкой, очередь
  движется.
- Курация памяти не блокирует ответы: её ведёт отдельный процесс
  (`make memory-worker`) или curation-loop unified task-worker под
  memory-lock; плановый скан и ручная кнопка ставят durable-задачи куратора.

## Прогрев на старте

После захвата advisory lock и инициализации трейсинга worker предзагружает SDK
провайдеров, объявленных в `LLMConfig`, и собирает базовые графы. Ленивые
импорты (`langchain_openai` и другие интеграции, `deepagents`) и компиляция
субагентов стоят секунды на Windows и иначе попадают в первый пользовательский
ход. Per-user графы с MCP-инструментами и выбранной моделью по-прежнему
собираются на первом ходе, но после прогретых импортов это доли секунды.

## Unified task worker

`SISYPHUS_UNIFIED_TASK_WORKER=true` переключает `worker` entrypoint на один
процесс с двумя loop'ами: run и курация памяти (curation-loop). Процесс держит
оба lock (21 и 22), поэтому отдельный `memory-worker` при нём не запускается
(`EXIT_ALREADY_RUNNING`). Unified-процесс не масштабируется: memory-lock один;
run-слоты добавляются обычными run-worker'ами. Без флага поведение прежнее:
`worker` + отдельный `memory-worker` (куратор).

## Куратор файловой памяти в memory-lock

При `FILE_MEMORY_ENABLED=true` и `curator_active=true` и `memory-worker`, и
unified task-worker запускают `TaskLoop` куратора (`TaskType.MEMORY_CURATION`)
внутри того же memory-lock (72401/22): отдельный процесс и lock для куратора
не вводятся. Конкурентность — 1; ручная задача claimable сразу после
постановки, плановый скан (`enqueue_due`) выполняется раз в
`FILE_MEMORY_CURATOR_SCAN_SECONDS`. Продление lease и проверка `attempts`
вокруг LLM-вызова выполняются в `MemoryCurationService`, а не общим loop;
потеря lease отменяет вызов без commit. При выключенном кураторе или
`FILE_MEMORY_ENABLED=false` curation-loop не создаётся; память при этом честно
выключена, а не пуста. Старт без доступной модели не падает: worker пишет
`WARNING`, а конкретная задача куратора завершается `failed` с безопасным
`error_code`.

## Ограничения

- Нельзя задавать одинаковый `SISYPHUS_WORKER_ID` двум процессам: fencing
  потеряет различие попыток, а lease-диагностика станет неоднозначной.
- Нельзя масштабировать UI без внешнего state manager: `ChatState` живёт в
  памяти процесса.
- Нельзя запускать второй memory-worker: куратор памяти должен иметь один
  порядок активаций.
- Автоповтора `interrupted` нет; допускается ровно один checkpoint-resume на
  сегмент до терминального `interrupted`, включая HITL-resume.

## Когда включать несколько run-worker'ов

Когда замеры показывают, что один процесс не держит очередь при 20 пользователях,
или когда нужен rolling restart без простоя. Включать после проверки
`SISYPHUS_WORKER_ALLOW_MULTIPLE=true` на стенде с реальным PostgreSQL и
PgBouncer.

Детали запусков и HITL — [src_application_runs](./src_application_runs.md),
эксплуатационные ограничения — [deployment](./deployment.md) и
[plan](../plans/plan.md).
