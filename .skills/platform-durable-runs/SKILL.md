---
name: platform-durable-runs
description: >-
  Изменение durable run lifecycle Sisyphus Platform: accept, worker claim,
  lease, fencing, journal, cancel, finalize и recovery. Используй при работе
  с очередью запусков, событиями и восстановлением. Не заменяй этот протокол
  generic background jobs.
metadata:
  version: "1.3.0"
  profile: "project-backend"
---

# Durable runs

## Восстанови state machine

1. Прочитай актуальные run ports, coordinator, worker и PostgreSQL adapters.
2. Найди допустимые статусы и переходы в коде и constraints.
3. Выпиши writers каждого перехода, event producer и transaction boundary.
4. Отдельно проследи normal completion, HITL pause, user cancel,
   lease loss, process shutdown и database failure.

Не выводи семантику статуса только из его названия.

## Сохрани права на исполнение

- Сервер определяет user и run identity; клиентские поля не дают владения.
- Проверяй обе части worker ownership: `worker_id` и `attempt`.
- Устаревшая попытка не пишет journal и не финализирует run.
- Потеря lease прекращает дальнейшие действия исполнителя.
- Shutdown процесса не превращай в пользовательскую отмену.
- UI не должен становиться альтернативным исполнителем durable run.

## Сохрани durable contract

- Приём run и его immutable input должны быть атомарны.
- Повтор с тем же idempotency key не создаёт вторую операцию.
- Другой command fingerprint при том же ключе отклоняется.
- Финальный статус, terminal event, история и другие участники
  атомарного финала сохраняют согласованность.
- Причины degraded не скрываются и не превращаются в completed.
- Порядок `seq` и event deduplication проверяются на уровне persistence.

Не добавляй внешний side effect в replayable участок, не определив
его идемпотентность, approval и обработку неизвестного исхода.

## Проверь отказы

Выбери относящиеся к изменению случаи:

- падение между двумя durable writes;
- конкурентный claim;
- stale attempt после перехвата;
- cancel одновременно с finalize;
- потеря heartbeat при молчащем stream;
- shutdown с активной дочерней task;
- checkpoint resume без повторного пользовательского хода;
- ошибка сохранения истории;
- повторная доставка события или команды.

Races проверяй независимыми соединениями и барьером, не последовательными
вызовами. Ассерти status, journal, history и отсутствие запрещённых writes.

## Project gotchas

- Проверь, что ownership `(worker_id, attempt)` применяется не только в
  `heartbeat`/`append`/`finalize`, но и в `transition`/`finish`.
- `save_resume_budget` и ownerless-пути (`lease=None`) могут писать после
  перехвата; проверь terminal/attempt guard отдельно.
- Существующий `tests/integration/test_postgres_run_races.py` покрывает
  `finalize`, но не все пути; добавь regression на найденную дыру.
- Один `worker_id` после рестарта — отдельный сценарий: leased_by-only guard
  его не ловит, нужен `attempt`.

## Async ownership

Для каждой task, stream, connection и client установи: кто создаёт, кто
наблюдает ошибку, кто отменяет/закрывает и когда cleanup должен закончиться.
Не оставляй fire-and-forget task без владельца.

- Не скрывай `CancelledError` общим fallback; завершай дочерние tasks и
  наблюдай их результат.
- Различай operation timeout, общий deadline, shutdown, lease loss и user
  cancel; не своди их к одному статусу.
- Закрывай async generators, HTTP responses и DB resources; cleanup не должен
  бесконечно удерживать shutdown.
- Не добавляй `asyncio.run` внутрь async-пути и не меняй глобальную
  event-loop policy ради одного адаптера.
- Для Windows проверь проектный способ запуска psycopg async и влияние на
  Playwright/остальные процессы.

Проверь отмену до первого события, во время I/O, при cleanup и при ошибке
соседней task; молчащий stream; исчерпанный pool; shutdown deadline.

## Результат

Покажи изменённые переходы, transaction/fencing guarantees,
failure matrix и фактические результаты тестов.
