# Наблюдаемость: статус исправлений

Исходный срез `observability_audit` (снимок `4043fbe`) удалён, история — в git.
Статус ведётся по факту кода и regression-тестов, а не по плану.
Снимок проверок ниже — на дату исходного среза и ревизии 2 (`e3f94d4`);
актуальный статус исправлений волн 2026-12 — в
[2026_12_quality_remediation](2026_12_quality_remediation.md), открытые пункты
сверены с кодом 2026-12-15.

## 1. Таксономия и инфраструктура

| Пункт | Статус | Доказательство |
|---|---|---|
| Граница `ERROR`/`FATAL`/`WARNING`/`INFO`/`DEBUG` | исправлено | `src/infrastructure/logging/logger.py` (docstring и уровни), `docs/arch/src_infrastructure.md` |
| Fail-closed маскирование | исправлено | `MaskingFilter._fail_closed`; `test_masking_failure_is_fail_closed` |
| Маскирование не-`str` сообщений и `stack_info` | исправлено | `_mask_message`, `_mask_exception`; существующие тесты маскирования |
| Обработчик root для сторонних `WARNING+` | исправлено | `_attach_root_handler` (не переопределяет уже настроенный root) |

## 2. P0

| # | Пункт | Статус | Доказательство |
|---|---|---|---|
| P0-1 | падение задачи worker-а | исправлено | `_process_guarded`, `_consume_task`; `test_worker_guarded_task_logs_unexpected_failure` |
| P0-2 | ложный `completed` без статуса | исправлено | `normalize_run_status` → `FAILED` + `WARNING`; `test_normalize_run_status_without_status_is_failed_not_completed` |
| P0-3 | причины отказа `append`/`finalize` | исправлено | reason-логи в `run_store_postgres.py` (`lease_lost`, `run_missing`, duplicate) |
| P0-4 | провал `send`/HITL в UI | исправлено | `chat/conversation.py::send/decide/cancel_run` → `ERROR` + ids; `workspace/sections/approvals.py` |
| P0-5 | polling без логов | исправлено | `follower.py` (все выходы), `state.follow_run` (outcome/error); `test_follower_logs_session_revocation_reason` |
| P0-6 | тихий `interrupted` | исправлено | `_ChatFollowPort.clear_run_id` → `WARNING` с предыдущим статусом |
| P0-7 | удаление аккаунта без аудита | исправлено | `workspace/sections/lifecycle.py::delete_account` → `INFO`/`ERROR` |
| P0-8 | epoch/job памяти | исправлено | `memory_store_postgres` epoch `WARNING`, `forget_all` `INFO`; `memory_jobs` failed/stale `ERROR`/`WARNING` |
| P0-9 | деградация недоказуема | исправлено | `mark_degraded` `WARNING` (first-wins), `consume_degraded_reason` `DEBUG`; `test_degraded_reason_is_logged_once_with_root_cause` |

## 3. P1 по подсистемам

| Подсистема | Что закрыто |
|---|---|
| Run lifecycle | терминал `INFO`, `last_seq`/`_finish` `ERROR` + `exc_info`, lease `ERROR` с `attempt`, `finalize` DEBUG/ERROR, `IdempotencyConflictError` `WARNING`, ACL `WARNING` |
| Воркеры | обязательная БД/режим → `FATAL`, чужой lock → `WARNING`; `worker_lock` acquire/release `INFO`, ошибки unlock `WARNING` |
| HITL | создание proposal `INFO`, ACL/version conflict `WARNING`, evidence `DEBUG`, resume `INFO`, degraded `ERROR` |
| Память | paused/disabled `WARNING`, controls/delete/forget/confirm `INFO`, LLM fallback `WARNING` |
| Безопасность | SSRF `WARNING` (схема/порт/credentials/private IP/DNS), failed login/lockout `WARNING`, share create/extend/revoke `INFO`, MCP activation/egress/delete `INFO`, ownership `WARNING`, upload 413 `WARNING` |
| Старт/конфиг | in-memory downgrade `ERROR`, LLM-extractor fallback `ERROR`, MCP allow-list пуст `WARNING`, reconcile `INFO` |
| Persistence/tracing | `checkpointer` fallback `ERROR` (вместо `FATAL`), ping/readiness `DEBUG`/`WARNING`, DDL `ERROR`, tracing degrade `ERROR`, autostart `ERROR`, masking processor `WARNING` |
| Инструменты | `fail_envelope` — единая точка: `WARNING` для `internal`/`unknown_outcome`/`unavailable`/`forbidden`, `DEBUG` для ожидаемых отказов |
| Scripts | фазы `db_release`, `RuntimeError` → код 2, нечитаемый файл `semantic_noise` → `warn`, `load_worker` без глобального `logging.disable` |
| Devtools | `uv` недоступен → `blocked`, отсутствие клиента → `skipped`, MCP-процессы получают allowlist env, `EPERM` не считается мёртвым процессом |

## 4. Регрессии

`tests/unit/test_observability_regressions.py` — 9 тестов: ложный статус, SSRF,
lockout, ACL/частичная очистка данных, degraded first-wins, envelope, polling,
fail-closed маскирование, падение задачи worker-а. Тест на digest инструмента
(`tests/unit/test_run_executor.py`) переведён на `DEBUG` по новой таксономии.

## 5. Проверки

- `make check` — **1160 passed, 76 skipped**, coverage **75.87%**.
- `make test-ui` — **4 passed** (Playwright + prod-сборка Reflex + worker).
- `make check-db` с `SISYPHUS_TEST_DATABASE_URL` — **76 passed**.
- `ruff check .`, `ruff format --check .`, `ty check src tests scripts devtools/audit` —
  зелёные на снимке после завершения параллельных работ.
- `devtools/agent`: `pytest` — 61 passed.
- `scripts/quality/semantic_noise.py` — 0 ошибок N1/N2/N9 после устранения
  блока `#` в `ui_reflex/app.py`; предупреждения N2/N4 гейт не валят.
- `scripts/quality/observability_lint.py` — на сверке 2026-12-15: 0 ошибок L1,
  102 предупреждения L2; с удалением `SILENT_CALLS` L2 репортит любой `except`
  без лога, `raise` и `noqa`, включая `cleanup()` после уведомления (счётчик
  зависит от снимка дерева).

Оба скрипта входят в гейты: `make check-fast` (`scripts/quality/pre_commit.sh`),
`make check` и CI job `gate`; ошибка N2 ≥ 4 строк или `FATAL` вне allowlist
блокирует контур. `FATAL_ALLOWED` дополнен
`bootstrap/entrypoints/task_worker.py`: unified-процесс без PostgreSQL, пула
или advisory lock не стартует — та же семантика, что у `worker.py`.

## 5a. Независимое ревью

Ревьюер (read-only, high reasoning) проверил коммиты среза и нашёл 3 замечания;
все закрыты:

- `ui_reflex/state.py` — неожиданный сбой приёма хода был `WARNING`; поднят до
  `ERROR` с `user_id`/`conversation_id` и `exc_info`.
- `logging/logger.py` — fail-closed стирал корреляционные поля; теперь
  `session_id`/`thread_id`/`user_id`/`run_id`/`conversation_id`/`worker_id`/`agent`
  сохраняются, регрессия проверяет `run_id` после сбоя маскирования.
- `agent_core/persistence/checkpointer.py` — downgrade в `InMemorySaver` был
  `WARNING`; поднят до `ERROR` в обеих ветках, как и заявлено в этом документе.

Претензий по PII, fail-closed рекурсии, `login_throttle._prune`, `worker_lock`
и уровням остальных событий у ревьюера не было.

`make check` целиком и `make test-ui`/`check-db` не запускались: в дереве
параллельные незакоммиченные изменения, а UI/DB-контуры требуют отдельного
стенда. Это ограничение снимка, а не результат среза.

`src/application/runs/worker.py` закоммичен отдельным слоем поверх HEAD
(без чужих правок выбора провайдера) и проверен
`tests/unit/test_observability_worker_regression.py`. Правки `turn.py` вошли в
коммит параллельного агента вместе с его выбором модели/провайдера и
присутствуют в HEAD; их наблюдаемость покрыта `tests/unit`.

## 6. P2/P3, закрытые дополнительно

- Словарь полей: `agent_id` вместо `agent`, `count` вместо `tools`/`skills`,
  `error_type` вместо `error` в логах агентного ядра, реестра и MCP.
- Дедупликация: startup-reconcile в контейнере → `DEBUG` (worker логирует сам),
  `runtime not initialized` остаётся только на границе auth, tool retry не
  дублирует `WARNING` внешнего `ToolErrorMiddleware`.
- DEBUG в store: история (`append`/дубликат), share (создание/коллизия),
  HITL (proposal/decision), требования снимка, каталог MCP-инструментов.
- `semantic_noise.py`: N4 распространён на `fatal`/`critical`/`exception`.
- `scripts/quality/observability_lint.py`: L1 — `FATAL` вне разрешённых файлов (error),
  L2 — любой `except` без лога, `raise` и `noqa` (warning; `SILENT_CALLS`
  удалён, поэтому `cleanup()` или уведомление пользователя не скрывают
  находку; импортированные логирующие helper'ы учитываются); L3 (warning) —
  обработчик только контрольного потока (`CancelledError`/`TimeoutError`/
  `StopAsyncIteration`) без лога и `contextlib.suppress(...)` без `noqa`.
  Гейт валит только L1.
- Devtools: `check` сохраняет хвост лога и помечает `pytest_counts_unavailable`,
  `phoenix trace` отдаёт `truncated`, `load_stand` ловит `psycopg.Error` и
  печатает старт/итог.

## 7. Осталось

- Часть исторических `except` без логов (предупреждения L2) — это
  осознанные best-effort ветки; каждая требует отдельного решения, а не
  массовой правки. После удаления `SILENT_CALLS` в этот список видны и ветки
  с уведомлением пользователя или очисткой — для них нужен явный лог или
  `noqa` с причиной.
- `app_config`/`env` логируют источники на `DEBUG`, но полная карта приоритетов
  источников (какой ключ переопределён) не выводится — сознательно, чтобы не
  печатать значения.
- Runtime-объём логов и спам на реальной нагрузке не измерялись.

## 8. Ревизия 2 (снимок `e3f94d4` + рабочее дерево)

Два независимых read-only аудита от 2026-11-15 сверены с кодом: часть пунктов уже
была закрыта выше, ниже — только остаток и его фактический статус. Доказательство —
символ в коде плюс regression-тест, который падает без исправления. Открытые
пункты этой ревизии перенесены в `docs/plans/plan.md` (раздел «P1 —
наблюдаемость: остаток ревизии 2») и здесь не дублируются.

### 8.1 Честность статусов (P1)

| # | Пункт | Статус | Доказательство |
|---|---|---|---|
| R2-1 | `GraphDrained` → `interrupted` без причины | закрыт | `executor._events_from_stream` (`GRAPH_DRAINED_CODE`, `GRAPH_DRAINED_MESSAGE`) → `run.terminal.error`, `app.runs.error_code` через `worker_finalize._finalize_terminal`; `test_stream_maps_drained_graph_to_interrupted`, `test_interrupted_run_keeps_its_cause_in_store` |
| R2-2 | `unknown_outcome`/`operation_in_progress` как `InvalidCommandError` | закрыт | `UnknownOutcomeError`/`OperationInProgressError` (`application/errors.py`), `_application_error` в `resolve_approval.py`; ERROR/WARNING в `WriteOperationRunner.run` с `run_id`, `operation_id`, `tool_name`, `error_type`; `test_unknown_write_outcome_is_not_a_client_error`, `test_pending_write_is_reported_as_operation_in_progress` |
| R2-3 | `normalize_run_status` → `FAILED` без владельца и без причины | закрыт | `normalize_run_status(raw, *, run_id, conversation_id)` + `RUNTIME_CONTRACT_CODE`; `_finish` ставит `error.code=runtime_contract` вместо `internal`; `test_normalize_run_status_without_status_is_failed_not_completed`, `test_missing_terminal_status_is_runtime_contract_not_internal` |
| R2-4 | UI `clear_run_id` → `interrupted` без причины | закрыт | `FollowPort.clear_run_id(run_id, reason=...)`, WARNING с `reason`/`previous_status`, notice `chat.follow.connection_lost`; `interrupted` теперь только из серверного `run.terminal` (connection-статус отделён); `test_clear_run_id_logs_reason_without_interrupted`, `test_clear_run_id_keeps_caller_notice`, `test_connection_status_never_writes_interrupted` |

### 8.2 Реальные L2-warning (6 из 61)

| Файл::символ | Статус | Доказательство |
|---|---|---|
| Механика бюджета повторов (удалена при выносе движка) | снято | модуль не входит в платформу |
| `application/memory/jobs.py::_execute_claimed` (`InvalidCommandError`) | закрыт | DEBUG `memory-кандидат пропущен` с `job_id`, `slot_key`, `code`; `test_rejected_candidate_is_skipped_with_debug_trace` |
| `application/tasks/memory_queue.py::_parse_token` | закрыт | WARNING `memory_lease_token_invalid` с `job_id` для отсутствующего и битого токена; `test_memory_sink_logs_broken_cas_token` |
| `ui_reflex/chat/share_state.py` (`ApplicationError`) | закрыт | WARNING `reflex: ссылка отклонена` с `code` (без токена); `test_shared_state_logs_rejection_code_without_token` |
| `ui_reflex/auth/routes.py::read_session_cookie` | закрыт | DEBUG на непригодный/неразбираемый заголовок: `header_len`, `cookie_names`, без значений; `test_unusable_cookie_header_is_logged_as_debug` |
| `application/support/docs.py::_safe_path` | закрыт | WARNING `docs_path_traversal` с `requested` (относительный путь, без корня ФС); `test_traversal_attempt_is_logged_without_absolute_path` |

### 8.3 Поля корреляции, дубли и уровни

| Пункт | Статус | Доказательство |
|---|---|---|
| executor: сбой получения handle/resume и generic-exception без владельца | закрыт | `user_id`/`conversation_id` в `extra`; `test_handle_failure_logs_run_owner`, `test_stream_hides_internal_exception_details_from_ui` |
| финальный INFO worker без владельца и кода ошибки | закрыт | `worker_finalize._finish`: `worker_id`, `conversation_id`, `error_code`; outer except — `worker_id`/`attempt`/`conversation_id` |
| дубль ERROR на двух слоях (цикл сопровождения) | закрыт | `follower.run` (страница не применена) → WARNING без `exc_info`, граница `follow_run` → ERROR со стеком: одно исключение — одно ERROR |
| INFO-метрика usage | закрыт | `executor._log_usage` → DEBUG (usage уже в `run.terminal` и `app.run_metrics`); `test_usage_log_stays_debug_not_business_event`; `docs/arch/src_infrastructure_agent_runtime.md` |

### 8.4 Что осталось открытым

| Пункт | Статус | Причина |
|---|---|---|
| Линтер L1/L2/L3: `SILENT_CALLS` удалён — любой `except` без лога/`raise`/`noqa` теперь warning, включая `cleanup()` после `notice`/`_fail`; `ImportFrom`-алиасы логирующих helper'ов учитываются, контрольный поток и `contextlib.suppress` — L3 (warning) | закрыт (сверка 2026-12-21) | `scripts/quality/observability_lint.py` (L1 error, L2/L3 warning; импортированный helper считается только если пишет лог вне вложенного `except`); `tests/unit/test_observability_lint.py` покрывает L2/L3/алиасы; счётчик L2/L3 зависит от снимка дерева и гейт не валит |
| `_interrupt_events`/`_batch_failure_events`: `run_id`/`user_id` в логе паузы HITL | закрыт (сверка 2026-12-21) | логи паузы HITL и отказа batch несут `run_id`/`user_id`/`conversation_id`; `tests/unit/infrastructure/test_observability_trace_attributes.py` |
| `tool_envelope.fail_envelope`: имя инструмента и `run_id` | закрыт (волна 2, `ceac386`) | `bootstrap/tools/tool_envelope.py::fail_envelope` пишет `tool_name`/`run_id`; `tests/unit/test_observability_regressions.py::test_tool_envelope_log_carries_tool_name_and_run_id` |
| `memory/jobs`: результат `mark_completed`/`mark_failed` игнорируется (CAS-отказ) | частично | `mark_failed` → WARNING с `job_id`/`user_id` (`ceac386`, `test_cas_conflict_on_mark_failed_is_logged`); `mark_completed` false в `_process` пока не логируется — требует решения по семантике повтора job |
| workspace-разделы (`history`/`mcp`/`memory`): `user_id`/`action` в логах | частично (сверка 2026-12-15) | `history` и часть `memory` несут `user_id`; `mcp._apply`/`add_server`, `memory._apply` без `user_id`, отдельного `action` нет |
| вход/выход пользователя на `INFO` с `user_id` | закрыт (волна 2, `ceac386`) | `ui_reflex/auth/routes.py` → INFO с `user_id`; `test_login_info_carries_user_id_without_pii`, `test_logout_info_carries_user_id` |
| `_closing`/`_consume` (`contextlib.suppress`) и дубль WARNING reconcile | закрыт (сверка 2026-12-21) | `contextlib.suppress` выделен в L3-предупреждение; дубль reconcile на `DEBUG`; см. `scripts/quality/observability_lint.py` |

### 8.5 Проверки среза

- `pytest tests/unit tests/contract` — полный контур **не запускался до конца**:
  в дереве параллельный workstream UI (на момент прогона `ImportError` в
  `workspace/components/{mcp,settings}.py` и промежуточная рассинхронизация i18n),
  поэтому полный гейт не характеризует этот срез.
- Scoped-контур по затронутым областям: `tests/unit/test_memory_jobs.py`,
  `tests/unit/application/{test_task_adapters,test_worker,test_hitl_decisions,test_operations}.py`,
  `tests/unit/{test_observability_regressions,test_run_executor}.py`,
  `tests/unit/application/support/test_docs_catalog.py`,
  `tests/unit/ui_reflex/{test_auth_routes,test_sharing_ui,test_follower}.py` —
  **193 passed**.
- `tests/unit/ui_reflex/test_state_and_components.py` (две регрессии
  `clear_run_id`) — зелёные на момент добавления; финальный повторный прогон
  заблокирован рефакторингом `workspace/components` того же параллельного
  среза, файл общий с ним.
- `ruff check`, `ruff format --check`, `ty check` по затронутым путям — чисто; `scripts/quality/semantic_noise.py` — 0 ошибок;
  `scripts/quality/observability_lint.py src/application src/ui_reflex
  src/infrastructure/agent_runtime` — 0 ошибок L1, 6 реальных предупреждений
  снято, остались исторические ложные (контрольный поток, защитный парсинг,
  `_fail`).
- E2E/DB-контуры не запускались: схема и миграции не менялись, полный гейт на
  этом снимке недоступен (см. выше).

## Ревизия 2026-12: первый срез P1

Срез `2026_12_observability_audit`: закрыта часть O-02/O-03/O-05, сквозной
трейс пока не полный.

| Пункт | Статус | Доказательство |
|---|---|---|
| O-02 метрики латентности | частично/остаток | миграции `241_run_metrics_latency`, `272_run_metrics_timing`; `RunMetrics` получил `claim_latency_ms`, `finalize_ms`, `checkpoint_bytes`; `checkpoint_ms` пока `NULL`; общий SQL — `run_metrics_sql.py` |
| O-03 корреляция логов worker | частично | `RunWorker._trace_scope` вокруг claim/execute; accept-логи в `trace_context`/`log_context`, auth-маршруты привязывают `log_context`; UI decide/cancel без спанов |
| O-05 атрибуты спана | частично | `run.error_code`, `run.first_token_ms`, `run.tool_calls`, `run.tool_failures`, `run.status`; `run.queue_wait_ms`/`run.checkpoint_ms` принимаются из metadata, worker их пока не передаёт |
| O-01 сквозной трейс | частично | есть спаны claim/execute/finalize worker'а и accept-спан (`phase='accept'`); UI decide/cancel и отдельный `run.finalize` без спанов |

Проверки: `tests/unit/test_run_metrics.py`,
`tests/unit/infrastructure/test_projection_metrics.py`,
`tests/unit/application/test_worker_trace.py` — 8 passed; migration применена
к `sisyphus_dev`, `make db-verify` — 68 SQL OK; `ruff`/`ty` по изменённым
файлам чисто. Integration с `--require-db` не запускался: тестовый DSN не
задан, dev-DSN запрещён контрактом.
