# `src/application/tasks` — контракт durable task core

Общий контракт для фоновых задач, которые отличаются доменной семантикой, но
имеют одинаковый жизненный цикл: взять → удержать → выполнить → завершить →
восстановить после сбоя. Сейчас типы — `agent_run`, `memory_curation` (куратор файловой памяти),
`skill_curation` (куратор пользовательских скиллов) и `trigger` (зарезервирован
для планировщика триггеров; сам планировщик работает отдельным циклом
`TriggerScheduler` под memory-lock 22); старая `memory_extraction` удалена
вместе с Memory v1. Единая таблица `app.tasks` не вводится — адаптеры работают
поверх существующих `app.runs`, `app.memory_curation_jobs` и
`app.skill_curation_jobs`.

**Статус:** контракт, адаптеры, `TaskLoop`, очередь куратора, unified task
worker и удаление транзитных дельт при терминале реализованы. Осталось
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
| memory_curation | `attempts` + `lease_until` в задаче, heartbeat loop не вызывает | истёкший `running` снова попадает в claimable-выборку; владение проверяется по `attempts` при каждом переходе |

У куратора нет отдельного фильтра claimable-набора по паузе: `update_paused`
проверяется в SQL-выборке `list_due_users`/`claim_job` и в `process_claimed`
(взятая задача возвращается в `pending` с `error_code='paused'`).
`memory_epoch` сверяется с `expected_epoch` до вызова модели и в транзакции
`finalize_curation`: сменившаяся epoch отбрасывает задачу (`discarded`), не
оставляя её вечно `pending`.

## Границы реализации

- Run-handler переиспользует `RunWorker.process`; терминал, события и HITL
  остаются в run-финализаторе. Отдельный generic run-outcome sink не нужен.
- Куратор использует `MemoryCurationService.process_claimed`/`run_claimed`;
  терминальный статус, watermark, ревизия и отметки inbox фиксируются одной
  транзакцией репозитория, а не `TaskOutcomeSink`.
- Продуктовые фоновые задачи (мониторинг внешних источников, напоминания) не
  добавляются.

## Адаптеры

- `RunTaskQueue`: `task_id = run_id`, claim/heartbeat/reconcile делегируются
  `RunCoordinator`; `list_claimable` читает записи одним `get_many`; `claim`
  без предварительного `get` атомарно отклоняет любой живой lease (включая
  свой); `RunTaskLease` несёт захваченную запись, `RunTaskHandler` не делает
  повторный `get`.
- `MemoryCurationTaskQueue` (`curation_queue.py`): `task_id = job_id`;
  `list_claimable` возвращает `pending`/просроченные `running` задачи
  владельца; `claim` вызывает `MemoryCurationService.claim_job` (атомарный
  `UPDATE ... RETURNING` с `attempts+1` и lease), `heartbeat` не продлевает
  lease (это делает сервис вокруг LLM-вызова), `reconcile_ownership` ничего не
  пишет, `backfill` вызывает `enqueue_due` (ограниченно ≤20 пользователей за
  скан).
- `MemoryCurationTaskHandler`: передаёт задачу в
  `MemoryCurationService.run_claimed(job_id, attempts)`; при несовпадении
  `attempts` или статуса `run_claimed` молча выходит.
- `SkillCurationTaskQueue`/`SkillCurationTaskHandler` (`skill_curation_queue.py`)
  повторяют CAS-контракт куратора памяти для `app.skill_curation_jobs`:
  `task_id = job_id`, `backfill=enqueue_due` (≤20), lease продлевает
  `SkillCurationService` вокруг вызова модели. При падении handler'а `TaskLoop`
  пишет в лог `job_id` (как у `MEMORY_CURATION`).
- `build_skill_curation_loop(service)`: `max_concurrent=1`, lease и
  `scan_seconds` из `SkillCuratorPolicy`, poll ≤1 с. `memory_worker` и unified
  `task_worker` запускают его рядом с куратором памяти и триггерами под
  memory-lock 22.
- `TaskLoop`: общий polling/claim/слоты/shutdown и периодические
  ownership/backfill sweep'ы; терминал пишет handler.
- `RunTaskHandler`: отдаёт claimed run существующему `RunWorker.process`, не
  дублирует события и финал.
- `build_memory_curation_loop(service)`: `max_concurrent=1`, lease из
  политики, poll ≤1 с, `reconcile_interval=scan_seconds` и
  `backfill_limit=20`. Loop не создаётся при выключенном кураторе или
  `FILE_MEMORY_ENABLED=false`.
- Unified entrypoint `task_worker` (`SISYPHUS_UNIFIED_TASK_WORKER`) держит
  run-lock 21 и memory-lock 22: параллельно крутит run-loop и curation-loop;
  отдельный `memory-worker` при нём не стартует. Run-слоты масштабируются
  обычными run-worker'ами, unified-процесс — один.

## Тесты

- `tests/unit/application/test_task_loop.py`, `test_task_contract.py`,
  `test_task_adapters.py` — контракт loop, run-адаптера и запусков.
- `tests/unit/application/test_memory_curation_task_queue.py` — CAS-очередь
  куратора: claim/lease/backfill/attempts, отсутствие heartbeat-продления.
- `tests/unit/application/test_skill_curation_task_queue.py` — CAS-очередь
  куратора скиллов и лог `job_id` при сбое handler'а.
- `tests/unit/test_task_worker_entrypoint.py`,
  `tests/unit/test_memory_curation_worker_entrypoints.py` — unified worker,
  locks и отказ второго memory-worker.
