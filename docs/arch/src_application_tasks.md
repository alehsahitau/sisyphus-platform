# `src/application/tasks` — контракт durable task core

Общий контракт для фоновых задач, которые отличаются доменной семантикой, но
имеют одинаковый жизненный цикл: взять → удержать → выполнить → завершить →
восстановить после сбоя. Сейчас типы — `agent_run` и `memory_extraction`;
единая таблица и единая реализация очереди в этот срез не входят.

**Статус:** контракт, адаптеры, `TaskLoop`, memory-handler, unified task worker
и удаление транзитных дельт при терминале реализованы (WP3.1–3.4). Осталось
production-подтверждение на реальном объёме.

## Границы

- `TaskQueuePort` отвечает только за claimable-набор, claim и восстановление
  владения. Он не пишет терминальный статус.
- `TaskHandler` исполняет один тип задачи. Терминальный исход handler передаёт
  в `TaskOutcomeSink`; loop не выбирает статус и не дописывает второй terminal.
- `TaskRecord.status` — opaque-строка конкретного типа: loop по ней не
  ветвится, claimable-набор определяет адаптер.
- `payload_ref` — идентификатор/ссылка на доменные данные, не PII и не секрет.

## Два режима владения

| Режим | Lease | Восстановление |
|---|---|---|
| run | `owner` + `attempt`, heartbeat с fencing | `reconcile_ownership`: повтор из checkpoint или `interrupted` |
| memory | `cas_token` (`updated_at`, `lease_until`), heartbeat не обязателен | повтор `running` с истёкшим lease; CAS не даёт второму завершить |

`write_paused` — фильтр claimable-набора, а не неудачная попытка. Epoch-проверка
остаётся в memory-handler после claim: stale-epoch — терминальный `discarded`
с system event, а не вечный `pending`.

## Границы реализации

- Run-handler переиспользует `RunWorker.process`; терминал, события и HITL
  остаются в run-финализаторе. Отдельный generic run-outcome sink не нужен.
- Memory-handler использует post-claim путь `MemoryJobService.process_claimed`;
  `MemoryOutcomeSink` остаётся для типизированных исходов.
- Единая `app.tasks` и миграция данных не входят — адаптеры работают поверх
  существующих `app.runs` и `app.memory_jobs`.
- Продуктовые фоновые задачи (мониторинг внешних источников, напоминания) не добавляются.

## Адаптеры

- `RunTaskQueue`: `task_id = run_id`, claim/heartbeat/reconcile делегируются
  `RunCoordinator`; `list_claimable` читает записи одним `get_many`; `claim`
  без предварительного `get` атомарно отклоняет любой живой lease (включая
  свой); `RunTaskLease` несёт захваченную запись, `RunTaskHandler` не делает
  повторный `get`.
- `MemoryTaskQueue`: `task_id = job_id`, `write_paused` фильтруется в
  claimable-наборе, claim — CAS, `reconcile_ownership` не нужен (истёкший
  `running` снова попадает в `list_pending`), `backfill` — `MemoryJobService.reconcile`.
- `MemoryOutcomeSink`: `completed/failed/deferred/discarded` → `mark_*` с
  CAS-токенами claim'а.
- `TaskLoop`: общий polling/claim/слоты/shutdown и периодические
  ownership/backfill sweep'ы; терминал пишет handler.
- `RunTaskHandler`: отдаёт claimed run существующему `RunWorker.process`, не
  дублирует события и финал.
- `MemoryTaskHandler`: claimed job проходит post-claim путь
  `MemoryJobService.process_claimed`; epoch/`write_paused` проверяются после
  claim с CAS-токенами.
- Unified entrypoint `task_worker` (`SISYPHUS_UNIFIED_TASK_WORKER`) держит
  run-lock 21 и memory-lock 22; отдельный memory-worker при нём не стартует.
  Run-слоты масштабируются обычными run-worker'ами, unified-процесс — один.
