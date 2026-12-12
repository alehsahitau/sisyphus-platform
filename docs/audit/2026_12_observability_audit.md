# Аудит наблюдаемости 2026-12

**Снимок кода:** `b006dc0` (2026-12-05; docs-коммит `5e90f95` не меняет код).
**Метод:** статический AST-разбор логирования, `observability_lint.py`,
сверка `logger.py`/`agent_tracing`/`run_metrics` с
[observability_remediation](observability_remediation.md); исходный срез
2026-11 удалён, его история — в git.
Runtime-нагрузка, реальный сбор логов и Phoenix-коллектор не запускались.

## 1. Итог

Базовая гигиена логирования в проекте сильная: структурный JSON, fail-closed
маскирование, root-handler для сторонних `WARNING+`, `log_context` с
`trace_id`/`span_id`, event-journal и `app.run_metrics`. Но **сквозной картины
run пока нет**:

- Phoenix-трейсы начинаются внутри агентского вызова, а не на accept/claim/
  finalize/UI; по трейсу нельзя восстановить путь запуска целиком.
- `app.run_metrics` содержит только терминальные usage/cost/wall-clock; в нём
  нет queue wait, claim/finalize latency, checkpoint latency/size, первого
  токена и tool-error rate.
- `log_context` выставляется только внутри `trace_context`; логи worker/UI/HTTP
  вне агентского спана не имеют единого `run_id`/`user_id`/`conversation_id`.
- `observability_lint` даёт 64 L2-предупреждения: 24 — хендлеры инструментов,
  где линтер намеренно считает `_fail` (алиас `fail_envelope`) silent-вызовом;
  остальные 40 — почти все намеренные ветки управления (детект IP-литерала,
  парсинг int/datetime, опциональный импорт, poll-timeout, накопление retry).
  Операционно значимых мест, где теряется причина инцидента, около 5
  (STT-503, очистка outbox, чтение docs, разбор эпизода, zlib-fallback).

## 2. Факты снимка

| Метрика | Значение |
|---|---|
| L1 (`FATAL` вне allowlist) | **0** |
| L2 (`except` без лога/noqa) | **64** |
| L2 в tool-хендлерах (`_fail`, политика линтера) | **24** |
| L2 на разбор (в основном намеренная ветка управления) | **40** |
| Операционно значимых silent-ветвей | **≈5** |
| Лог-вызовы в `src/` | **699** |
| DEBUG / INFO / WARNING / ERROR / FATAL | **97 / 131 / 345 / 108 / 17** |
| `exception` | 1 |
| Тесты наблюдаемости | **34** (логирование, линтер, регрессии worker/HITL) + span-masking |

Перекос: `WARNING` — 49% вызовов. Часть — ожидаемые ACL/лимиты/retry, но без
sampling/дедупликации это риск alert fatigue. `DEBUG` в application/UI всё ещё
меньше, чем хотелось бы для разбора инцидентов.

## 3. Находки

| ID | P | Находка | Evidence | Impact |
|---|---|---|---|---|
| O-01 | P1 | Нет end-to-end трейса run: `trace_context` только вокруг агента/субагентов/executor/memory job | `src/agent_core/agents/factory.py:129,218`, `subagents.py:601,628,740`, `src/infrastructure/agent_runtime/executor.py:295`, `src/application/memory/jobs.py:492`; нет span в `RunWorker`, `worker_finalize`, auth/UI routes | Нельзя увидеть accept → claim → execute → finalize → UI как один trace; медленный/зависший run диагностируется по логам разных процессов |
| O-02 | P1 | Метрики покрывают только терминальную экономику | `app.run_metrics` (`db/migrations/040_runs_lifecycle/030_run_metrics.sql`): run_id, agent_id, status, provider/model, tokens, cost_usd, degraded_reason, wall_clock_ms, created_at. DTO `RunMetrics` (`src/application/runs/dto.py:258`) не содержит `wall_clock_ms` — колонку пишет store отдельно. `queue_wait_sec` логируется при claim (`src/application/runs/coordinator.py:286`), но не становится метрикой. Нет queue/claim/finalize/checkpoint/first-token/tool-error | Нет SLO и алертов на очередь, простой worker, деградацию и latency до первого текста |
| O-03 | P1 | `log_context` не привязан на границах worker/UI/HTTP | `log_context` вызывается только из `trace_context` (`agent_tracing/context.py:136`); worker/UI/HTTP логи добавляют `extra` вручную и не всегда | Записи одного run нельзя надёжно сгруппировать по `run_id`/`user_id`/`conversation_id` |
| O-04 | P2 | Несколько silent-ветвей без следа причины | `auth/routes.py:507` (STT 503 без лога), `chat/state.py:1189` (`ApplicationError` → пустой outbox), `docs/catalog.py:127,147,175` (`OSError` → doc пропадает), `experience_store_postgres.py:78,89` (битый enum/datetime → дефолт), `resume_extractor.py:364` (zlib → raw). Последние три — намеренные safe-defaults, но без `DEBUG` их срабатывание не видно | STT-сбой и сбой загрузки outbox не оставляют следа; битые данные памяти тихо нормализуются |
| O-05 | P2 | В спане run нет `run.error_code`, queue/checkpoint/latency полей | `_run_span_attributes` (`src/infrastructure/agent_runtime/stream_helpers.py:197`) пишет provider/model/tokens/cost/degraded; поля ошибки и задержек отсутствуют | Упавший run в Phoenix не отличим по коду ошибки и не показывает, где потеряно время |
| O-06 | P2 | Health/readiness не проверяют worker | `/healthz` — только процесс, `/readyz` — БД/схема (`src/ui_reflex/auth/routes.py:349,375`); нет liveness worker, возраста lease, глубины очереди | Worker может быть мёртв, а UI/readiness остаются зелёными |
| O-07 | P2 | Нет клиентской телеметрии | В UI нет отправки console/page errors в backend; E2E собирает их только в Playwright | Ошибки браузера у пользователя не видны в эксплуатации |
| O-08 | P2 | Высокий WARNING-поток без rate-limit/дедупликации | 345 warning-вызовов; топ: `ui_reflex/chat/state.py` 17, `auth/routes.py` 16, `worker_execution.py` 12, `worker_finalize.py` 12, `url_guard.py` 11 | Ожидаемые ACL/лимиты могут маскировать реальные инциденты |
| O-09 | P3 | Линтер L2 даёт ложные срабатывания и не покрывает уровни/поля | `observability_lint.py`: `SILENT_CALLS`/алиасы, контрольный поток, `contextlib.suppress`; 24 срабатывания в `*_tools.py` — намеренная политика линтера, а не дефект кода; L2 не валит гейт | Долг не виден в CI, а ручной triage 64 предупреждений дорог |
| O-10 | P3 | Нет стратегии хранения/агрегации логов в приложении | Логи идут в stdout/Docker, без rotation/sampling/централизованного коллектора в репозитории | Объём и retention логов зависят от стенда, не от контракта приложения |

## 4. Что уже хорошо

- `JsonFormatter`, `ProfileFilter`, `MaskingFilter` с fail-closed; тесты
  `test_masking_failure_is_fail_closed`, `test_log_context_and_trace_context_correlation`.
- `trace_context` синхронизирует OpenInference и `log_context`; `trace_id`/
  `span_id` попадают в JSON-лог.
- Маскирование Phoenix-спанов: `MaskingSpanProcessor`/`MaskingSpanExporter`,
  тест на PII/секреты в атрибутах и events.
- `app.run_metrics` отделён от горячей `app.runs`, пишется терминальной
  транзакцией; `run.terminal`/журнал событий дают источник для UI.
- `/readyz` логирует переходы, а не каждый probe; `run.error_code` есть в
  `app.runs` и `run.terminal`.
- `observability_lint` уже ловит `FATAL` вне allowlist и часть silent `except`.

## 5. Что делать

**P1 — сквозная картина run**

1. Добавить OTel-спаны на границах: `run.accept`, `run.claim`, `run.execute`
   (уже частично), `run.finalize`, `run.cancel`, `run.resume`, HTTP
   `auth.*`/`ui.send`/`ui.decide`, `db.pool.wait`. Пропагировать `run_id`/
   `conversation_id`/`user_id`/`worker_id`/`attempt` в атрибуты.
2. Добавить в `RunMetrics`/`run_metrics` поля: `queue_wait_ms`,
   `claim_latency_ms`, `first_token_ms`, `finalize_ms`, `checkpoint_ms`,
   `checkpoint_bytes`, `tool_calls`, `tool_failures`, `degraded_reason`.
   Считать их в worker/executor, писать той же терминальной транзакцией.
3. Привязать `log_context` на границах: `accept_turn`, `RunWorker.process`,
   `worker_finalize`, UI `send`/`decide`/`cancel`, HTTP auth. Не дублировать
   `extra` в каждом логе.
4. В спан добавить `run.status`, `run.error_code`, `run.degraded_reason`,
   `run.queue_wait_ms`, `run.first_token_ms`, `run.checkpoint_ms`.

**P2 — эксплуатация**

5. Определить SLO и алерты: p95 `enqueue→claim`, p95 run, доля `degraded`,
   stale lease, queue depth, 5xx/429, first-token latency.
6. Расширить `/readyz` или добавить `/metrics`: worker liveness/lease age,
   queue depth, pool wait; не смешивать с публичным `/healthz`.
7. Triage ≈5 реальных silent-ветвей: STT 503 — `WARNING` с `error_type`;
   `chat/state` outbox — `WARNING`; `docs/catalog` — `DEBUG`; разбор эпизода
   памяти — `WARNING`; zlib-fallback — `DEBUG`. Остальные 35 пометить `noqa`
   с причиной или внести в allowlist линтера как намеренные ветки.
8. Улучшить `observability_lint`: alias `fail_envelope`, контрольный поток,
   `contextlib.suppress`, проверка `error_type`/`exc_info` для `ERROR` и
   наличие корреляционных полей в ключевых событиях.
9. Добавить клиентский error-report (bounded, без PII) или явно принять
   отсутствие.

**P3 — гигиена**

10. Sampling/дедупликация ожидаемых WARNING; не логировать один отказ на
    каждый polling tick.
11. Зафиксировать политику хранения логов (stdout/Docker, rotation/retention,
    внешний коллектор) в `deployment.md`.

## 6. Пробелы аудита

- Не измерялись фактический объём/спам логов, latency и стоимость трейсинга.
- Phoenix-коллектор и реальные спаны не проверялись.
- Не проверялись production-нагрузка, multi-worker и поведение при потере
  коллектора.
- 40 L2 классифицированы по AST: большинство — намеренные ветки, но часть
  требует решения владельца, а не автоматической правки.
